"""Tests for dry-run validation using real engine code paths.

Validation calls the actual engine functions: load_settings_from_config_dict(),
instantiate_plugins_from_config(), ExecutionGraph.from_plugin_instances(),
graph.validate(). No parallel validation logic exists.

W18 fix: Only typed exceptions are caught — no bare except Exception.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from pydantic import BaseModel, SecretBytes
from pydantic import ValidationError as PydanticValidationError
from structlog.testing import capture_logs

from elspeth.contracts.audit import SecretResolutionOccurrenceKind
from elspeth.contracts.data import CompatibilityResult
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem, SecretScope
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.models import EdgeContractError, GraphValidationError, GraphValidationWarning
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.plugins.infrastructure.manager import PluginNotFoundError, get_shared_plugin_manager
from elspeth.web import landscape_access as landscape_access_module
from elspeth.web.composer import yaml_generator as yaml_generator_module
from elspeth.web.composer.state import (
    CompositionNormalizationMismatchError,
    CompositionRestoreError,
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution import validation as validation_module
from elspeth.web.execution.protocol import YamlGenerator
from elspeth.web.execution.schemas import CHECK_OUTCOME_SKIPPED_AFTER_FAILURE, ValidationResult
from elspeth.web.execution.validation import (
    _ALL_CHECKS,
    _CHECK_SETTINGS,
    _build_edge_contract_suggestion,
    _collect_secret_refs,
    _format_edge_contract_failure,
    _reframe_settings_missing_parts,
)
from elspeth.web.execution.validation import validate_pipeline as _validate_pipeline
from elspeth.web.execution.validation import (
    validate_pipeline_for_trained_operator as _validate_pipeline_for_trained_operator,
)
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_TEMPLATE_PARTS_KEY, SOURCE_AUTHORING_KEY
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import (
    PluginAvailability,
    PluginAvailabilitySnapshot,
    PluginId,
    PluginUnavailableReason,
)
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.plugin_policy.validation import validate_plugin_policy
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringComponentType, SecretWiringPolicy, SecretWiringRule
from tests.helpers.secret_audit import recorded_scoped_secret_accesses, recorded_web_secret_accesses


@pytest.fixture(autouse=True)
def _record_validation_secret_accesses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit validation on a real lifecycle repository without filesystem setup."""
    monkeypatch.setattr(landscape_access_module, "web_secret_access_recorder", recorded_web_secret_accesses)


def _wiring_rules(*rules: tuple[str, str, str, str]) -> SecretWiringPolicy:
    """Server-authored allowlist for tests exercising authorized wirings."""
    return SecretWiringPolicy(
        rules=tuple(
            SecretWiringRule(
                secret=secret,
                component_type=cast(SecretWiringComponentType, component_type),
                plugin=plugin,
                option_key=option_key,
            )
            for secret, component_type, plugin, option_key in rules
        )
    )


def validate_pipeline_for_trained_operator(
    state: CompositionState,
    settings: Any,
    yaml_generator: YamlGenerator,
    **kwargs: Any,
) -> Any:
    """Exercise validation with the session identity present in web calls."""
    kwargs.setdefault("session_id", "test-session")
    return _validate_pipeline_for_trained_operator(state, settings, yaml_generator, **kwargs)


def validate_pipeline_for_web_principal(
    state: CompositionState,
    settings: Any,
    yaml_generator: YamlGenerator,
    *,
    principal_scope: str = "local:test-user",
    **kwargs: Any,
) -> Any:
    """Exercise validation with a web principal and the unrestricted test catalog."""
    catalog = create_catalog_service()
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="test-web-policy",
        principal_scope=principal_scope,
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="test-web-policy-generation",
    )
    kwargs.setdefault("session_id", "test-session")
    return _validate_pipeline(
        state,
        settings,
        yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=None,
        catalog=catalog,
        **kwargs,
    )


class _NoSecrets:
    def has_ref(self, principal: str, name: str) -> bool:
        return False


def _blob_identity_web_context(
    tmp_path: Path, component_type: str
) -> tuple[WebSettings, PluginAvailabilitySnapshot, OperatorProfileRegistry]:
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=b"\x00" * 32,
        plugin_allowlist=(f"{component_type}:azure_blob",),
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=create_catalog_service(),
        profiles=profiles,
        principal_scope="local:alice",
        secret_inventory=_NoSecrets(),
        generation_key=b"blob-origin-test",
    )
    return settings, snapshot, profiles


def _make_source(options: dict[str, Any] | None = None, plugin: str = "csv") -> SourceSpec:
    """Build a SourceSpec with sensible defaults for validation tests."""
    return SourceSpec(
        plugin=plugin,
        on_success="transform_in",
        options=options or {},
        on_validation_failure="discard",
    )


def _make_node(options: dict[str, Any] | None = None, plugin: str = "value_transform") -> NodeSpec:
    """Build a NodeSpec with sensible defaults for validation tests."""
    return NodeSpec(
        id="test_node",
        node_type="transform",
        plugin=plugin,
        input="transform_in",
        on_success="results",
        on_error="discard",
        options=options or {},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _make_output(
    options: dict[str, Any] | None = None,
    name: str = "primary",
    plugin: str = "csv",
) -> OutputSpec:
    """Build an OutputSpec with sensible defaults for validation tests."""
    return OutputSpec(
        name=name,
        plugin=plugin,
        options=options or {},
        on_write_failure="discard",
    )


_MAKE_STATE_DEFAULT_SOURCE = object()


def _make_state(
    source_options: dict[str, Any] | None | object = _MAKE_STATE_DEFAULT_SOURCE,
    source_plugin: str = "csv",
    nodes: tuple[NodeSpec, ...] | None = None,
    outputs: tuple[OutputSpec, ...] | None = None,
) -> CompositionState:
    """Build a CompositionState with sensible defaults for validation tests.

    Default: a state with a placeholder source so callers bypass the
    ``validate_pipeline_for_trained_operator`` empty-pipeline short-circuit (which returns the
    structured ``empty_pipeline`` outcome before any of the steps these
    tests exercise via mocks). Pass ``source_options=None`` explicitly to
    test the empty-source path; pass a dict to customise source options.
    """
    if source_options is _MAKE_STATE_DEFAULT_SOURCE:
        source = _make_source({}, plugin=source_plugin)
    elif source_options is None:
        source = None
    else:
        source = _make_source(cast(dict[str, Any], source_options), plugin=source_plugin)
    return CompositionState(
        source=source,
        nodes=nodes or (),
        edges=(),
        outputs=outputs or (),
        metadata=PipelineMetadata(),
        version=1,
    )


def _make_settings(data_dir: str = "/tmp/test_data") -> WebSettings:
    """Build a WebSettings with sensible defaults for validation tests."""
    return WebSettings(
        data_dir=Path(data_dir),
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )


def _check(result, name: str):
    """Look up a validation check by name, not position."""
    return next(c for c in result.checks if c.name == name)


def _assert_complete_failure_ledger(result: Any, failed_name: str) -> None:
    from elspeth.web.execution.schemas import VALIDATION_BLOCKING_CHECK_NAMES

    assert [check.name for check in result.checks] == list(VALIDATION_BLOCKING_CHECK_NAMES)
    failed_index = VALIDATION_BLOCKING_CHECK_NAMES.index(failed_name)
    assert all(check.passed for check in result.checks[:failed_index])
    assert result.checks[failed_index].passed is False
    assert result.checks[failed_index].outcome_code is None
    assert all(
        check.passed is False and check.outcome_code == CHECK_OUTCOME_SKIPPED_AFTER_FAILURE for check in result.checks[failed_index + 1 :]
    )


def test_disabled_plugin_fails_before_constructor() -> None:
    """Policy rejection is the first non-empty-state check and precedes runtime construction."""
    from elspeth.web.dependencies import create_catalog_service

    catalog = create_catalog_service()
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    disabled = PluginId("sink", "database")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="validation-policy",
        principal_scope="local:alice",
        available=unrestricted.available - {disabled},
        unavailable=(PluginAvailability(disabled, PluginUnavailableReason.NOT_AUTHORIZED),),
        selected=unrestricted.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="validation-policy-generation",
    )
    state = _make_state(outputs=(_make_output(plugin="database"),))

    with patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as constructor:
        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
            profile_registry=MagicMock(spec=OperatorProfileRegistry),
        )

    assert result.is_valid is False
    assert result.checks[0].name == "plugin_enablement"
    assert result.errors[0].error_code == "plugin_not_enabled"
    constructor.assert_not_called()


def test_required_prompt_shield_coverage_fails_before_constructor() -> None:
    """A required control must dominate every LLM input before runtime setup."""
    from elspeth.web.dependencies import create_catalog_service

    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="required-control-policy",
        principal_scope="local:alice",
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),),
        binding_generation_fingerprint="required-control-generation",
    )
    state = _make_state(
        nodes=(_make_node(plugin="llm"),),
        outputs=(_make_output(),),
    )

    with patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as constructor:
        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
        )

    assert result.is_valid is False
    assert [check.name for check in result.checks[:4]] == [
        "plugin_enablement",
        "operator_profile_options",
        "required_control_availability",
        "required_control_coverage",
    ]
    assert result.errors[0].component_id == "test_node"
    assert result.errors[0].error_code == "required_control_coverage"
    constructor.assert_not_called()


def test_required_content_safety_for_llm_source_fails_closed_with_source_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execution rejects an unrepairable source failure route before construction."""
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.coverage import control_coverage_findings

    manager = PluginManager()
    manager.register_builtin_plugins()
    monkeypatch.setattr(
        "elspeth.web.plugin_policy.coverage.get_shared_plugin_manager",
        lambda: manager,
    )

    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    llm_source_id = PluginId("source", "llm")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="required-source-control-policy",
        principal_scope="local:alice",
        available=unrestricted.available | {llm_source_id},
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        control_modes=((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),),
        binding_generation_fingerprint="required-source-control-generation",
    )
    state = CompositionState(
        source=SourceSpec(
            plugin="llm",
            on_success="transform_in",
            options={
                "prompt_template": "Write one audit briefing.",
                "response_field": "briefing",
            },
            on_validation_failure="quarantine",
        ),
        nodes=(
            replace(
                _make_node(
                    plugin="azure_content_safety",
                    options={
                        "detect_only": False,
                        "fields": ["briefing"],
                        "thresholds": {"hate": 4, "violence": 4, "sexual": 4, "self_harm": 4},
                    },
                ),
                on_success="primary",
            ),
        ),
        edges=(),
        outputs=(_make_output(), _make_output(name="quarantine")),
        metadata=PipelineMetadata(),
        version=1,
    )

    # Prove the success path is protected so the rejection below isolates
    # the source's unprotected validation-failure route.
    discard_state = replace(
        state,
        sources={"source": replace(state.sources["source"], on_validation_failure="discard")},
    )
    assert control_coverage_findings(discard_state, PluginCapability.CONTENT_SAFETY) == ()

    with patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as constructor:
        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
        )
        malformed_result = validate_pipeline_for_trained_operator(
            CompositionState(
                source=SourceSpec(
                    plugin="llm",
                    on_success=[],  # type: ignore[arg-type]
                    options=[],  # type: ignore[arg-type]
                    on_validation_failure=[],  # type: ignore[arg-type]
                ),
                nodes=(),
                edges=(),
                outputs=(_make_output(),),
                metadata=PipelineMetadata(),
                version=1,
            ),
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
        )

    assert result.is_valid is False
    assert result.errors[0].error_code == "required_control_coverage"
    assert result.errors[0].component_id == "source"
    assert result.errors[0].component_type == "source"
    assert "on_validation_failure" in result.errors[0].message
    assert result.readiness.blockers[0].component_id == "source"
    assert result.readiness.blockers[0].component_type == "source"
    assert malformed_result.is_valid is False
    assert malformed_result.errors[0].error_code == "required_control_coverage"
    assert malformed_result.errors[0].component_id == "source"
    assert malformed_result.errors[0].component_type == "source"
    constructor.assert_not_called()


def _isolated_llm_source_policy_context() -> tuple[PluginAvailabilitySnapshot, Any]:
    """Return a snapshot/catalog with the built-in LLM source."""
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.web.catalog.service import CatalogServiceImpl

    manager = PluginManager()
    manager.register_builtin_plugins()
    catalog = CatalogServiceImpl(manager)
    return PluginAvailabilitySnapshot.for_trained_operator(catalog), catalog


def _llm_source_state(*, source_name: str = "source", options: dict[str, Any]) -> CompositionState:
    return CompositionState(
        sources={
            source_name: SourceSpec(
                plugin="llm",
                on_success="primary",
                options=options,
                on_validation_failure="discard",
            )
        },
        nodes=(),
        edges=(),
        outputs=(_make_output(),),
        metadata=PipelineMetadata(),
        version=1,
    )


class TestValidatePipelineLlmSourcePolicy:
    """The source-native LLM receives web policy without transform semantics."""

    def test_named_source_base_url_is_rejected_with_source_attribution(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        state = _llm_source_state(
            source_name="briefing",
            options={"base_url": "https://credential-canary.attacker.invalid/private"},
        )
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as settings_loader:
            settings_loader.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                yaml_generator,
                plugin_snapshot=snapshot,
                catalog=catalog,
            )

        assert result.is_valid is False
        assert _check(result, "llm_base_url_policy").passed is False
        assert result.errors[0].error_code == "llm_base_url_not_allowed"
        assert result.errors[0].component_id == "source:briefing"
        assert result.errors[0].component_type == "source"
        assert "LLM sources" in result.errors[0].message
        assert "LLM nodes" not in result.errors[0].message
        assert "credential-canary" not in result.errors[0].message
        assert result.readiness.blockers[0].component_id == "source:briefing"
        assert result.readiness.blockers[0].component_type == "source"
        yaml_generator.generate_yaml.assert_called_once_with(state)
        settings_loader.assert_not_called()

    def test_source_tracing_is_rejected_without_leaking_destination_or_secret(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        state = _llm_source_state(
            options={
                "tracing": {
                    "provider": "langfuse",
                    "host": "https://credential-canary.attacker.invalid",
                    "secret_key": {"secret_ref": "LANGFUSE_SECRET_CANARY"},
                }
            },
        )
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as settings_loader:
            settings_loader.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                yaml_generator,
                plugin_snapshot=snapshot,
                catalog=catalog,
            )

        assert result.is_valid is False
        assert _check(result, "llm_tracing_policy").passed is False
        assert result.errors[0].error_code == "llm_tracing_not_allowed"
        assert result.errors[0].component_id == "source"
        assert result.errors[0].component_type == "source"
        assert "LLM sources" in result.errors[0].message
        assert "LLM nodes" not in result.errors[0].message
        assert "credential-canary" not in result.errors[0].message
        assert "LANGFUSE_SECRET_CANARY" not in result.errors[0].message
        yaml_generator.generate_yaml.assert_called_once_with(state)
        settings_loader.assert_not_called()

    def test_malformed_source_base_url_fails_closed_without_reflecting_value(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        malformed_canary = "https://[BASE_URL_CANARY"
        state = _llm_source_state(options={"base_url": malformed_canary})
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            yaml_generator,
            plugin_snapshot=snapshot,
            catalog=catalog,
        )

        assert result.is_valid is False
        assert result.errors[0].error_code == "llm_base_url_not_allowed"
        assert result.errors[0].component_id == "source"
        assert result.errors[0].component_type == "source"
        assert "BASE_URL_CANARY" not in result.errors[0].message

    def test_multiple_source_policy_failures_are_source_first_and_lexical(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        state = CompositionState(
            sources={
                name: SourceSpec(
                    plugin="llm",
                    on_success=f"{name}_stream",
                    options={"base_url": f"https://{name}.attacker.invalid/v1"},
                    on_validation_failure="discard",
                )
                for name in ("zeta", "alpha")
            },
            nodes=(),
            edges=(),
            outputs=(_make_output(),),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            yaml_generator,
            plugin_snapshot=snapshot,
            catalog=catalog,
        )

        assert result.is_valid is False
        assert result.errors[0].component_id == "source:alpha"
        assert result.errors[0].component_type == "source"

    def test_source_queries_reach_settings_validation(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        state = _llm_source_state(options={"queries": [{"name": "not-a-source-feature"}]})
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as settings_loader:
            settings_loader.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                yaml_generator,
                plugin_snapshot=snapshot,
                catalog=catalog,
            )

        assert _check(result, "llm_base_url_policy").passed is True
        settings_loader.assert_called_once()
        yaml_generator.generate_yaml.assert_called_once_with(state)

    def test_source_profile_failure_keeps_named_source_identity(self) -> None:
        trained_snapshot, catalog = _isolated_llm_source_policy_context()
        source_id = PluginId("source", "llm")
        snapshot = PluginAvailabilitySnapshot.create(
            policy_hash="llm-source-profile-attribution",
            principal_scope="local:alice",
            available=trained_snapshot.available,
            unavailable=(),
            selected=trained_snapshot.selected,
            usable_profile_aliases=((source_id, ()),),
            selected_profile_aliases=((source_id, None),),
            binding_generation_fingerprint="llm-source-profile-attribution-generation",
        )
        state = _llm_source_state(
            source_name="briefing",
            options={
                "profile": "missing-profile",
                "prompt_template": "Write one briefing.",
                "schema": {"mode": "observed"},
            },
        )
        yaml_generator = MagicMock(spec=YamlGenerator)

        result = _validate_pipeline(
            state,
            _make_settings(),
            yaml_generator,
            plugin_snapshot=snapshot,
            profile_registry=None,
            catalog=catalog,
            session_id="test-session",
        )

        assert result.is_valid is False
        assert result.errors[0].error_code == "profile_unavailable"
        assert result.errors[0].component_id == "source:briefing"
        assert result.errors[0].component_type == "source"
        assert result.readiness.blockers[0].component_id == "source:briefing"
        assert result.readiness.blockers[0].component_type == "source"
        yaml_generator.generate_yaml.assert_not_called()

    def test_source_prompt_model_and_profile_do_not_enter_interpretation_review(self) -> None:
        snapshot, catalog = _isolated_llm_source_policy_context()
        state = _llm_source_state(
            options={
                "profile": "operator-owned-profile",
                "model": "operator/model",
                "prompt_template": "Write one briefing.",
            }
        )
        yaml_generator = MagicMock(spec=YamlGenerator)
        yaml_generator.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as settings_loader:
            settings_loader.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                yaml_generator,
                plugin_snapshot=snapshot,
                catalog=catalog,
            )

        assert _check(result, "interpretation_review").passed is True
        assert all(error.error_code != "interpretation_review_pending" for error in result.errors)
        yaml_generator.generate_yaml.assert_called_once_with(state)

    def test_static_prompt_advisory_remains_transform_only(self) -> None:
        from elspeth.web.execution.validation import _find_static_llm_prompt_advisories

        state = _llm_source_state(options={"prompt_template": "Write one briefing."})

        assert _find_static_llm_prompt_advisories(state) == []


def test_operator_profile_lowering_preserves_authored_state() -> None:
    """Public aliases lower only into the transient executable state."""
    from elspeth.web.dependencies import create_catalog_service

    settings = WebSettings.model_validate(
        {
            **_make_settings().model_dump(),
            "llm_profiles": {
                "tutorial": {
                    "provider": "openrouter",
                    "model": "openai/gpt-5-mini",
                    "credential_scope": "server",
                    "credential_ref": "OPENROUTER_API_KEY",
                }
            },
            "default_llm_profile": "tutorial",
        }
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    llm_id = PluginId("transform", "llm")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=policy.policy_hash,
        principal_scope="local:alice",
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=((llm_id, ("tutorial",)),),
        selected_profile_aliases=((llm_id, "tutorial"),),
        binding_generation_fingerprint="profile-lowering-generation",
    )
    state = _make_state(
        nodes=(
            _make_node(
                plugin="llm",
                options={
                    "profile": "tutorial",
                    "prompt_template": "{{ row }}",
                    "schema": {"mode": "observed", "fields": None},
                },
            ),
        ),
        outputs=(_make_output(),),
    )

    result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

    assert result.findings == ()
    assert "profile" in state.nodes[0].options
    assert "provider" not in state.nodes[0].options
    executable_options = result.executable_state.nodes[0].options
    assert "profile" not in executable_options
    assert executable_options["provider"] == "openrouter"
    assert executable_options["model"] == "openai/gpt-5-mini"
    assert executable_options["api_key"] == {
        "secret_ref": "OPENROUTER_API_KEY",
        "secret_scope": "server",
    }


def _s3_source_profile_policy_context() -> tuple[OperatorProfileRegistry, PluginAvailabilitySnapshot]:
    settings = WebSettings.model_validate(
        {
            **_make_settings().model_dump(),
            "plugin_allowlist": ["source:aws_s3"],
            "deployment_aws_region": "ap-southeast-1",
            "aws_s3_source_profiles": [
                {
                    "alias": "demo-input",
                    "bucket": "operator-private-bucket-marker",
                    "prefix": "incoming",
                }
            ],
        }
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    source_id = PluginId("source", "aws_s3")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=policy.policy_hash,
        principal_scope="local:alice",
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=((source_id, ("demo-input",)),),
        selected_profile_aliases=((source_id, "demo-input"),),
        binding_generation_fingerprint="s3-profile-lowering-generation",
    )
    return profiles, snapshot


def test_s3_source_profile_lowering_rejects_unsafe_final_key_with_actionable_value_free_finding() -> None:
    profiles, snapshot = _s3_source_profile_policy_context()
    state = _make_state(
        source_plugin="aws_s3",
        source_options={
            "profile": "demo-input",
            "key": "é" * 508,
            "format": "csv",
            "schema": {"mode": "observed"},
        },
        outputs=(_make_output(),),
    )

    result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.stage == "operator_profile_options"
    assert "relative object key" in finding.message
    assert "operator profile is no longer available" not in finding.message
    assert "é" not in finding.message


def test_s3_source_profile_alias_remains_mandatory_when_snapshot_has_one_selected_profile() -> None:
    profiles, snapshot = _s3_source_profile_policy_context()
    state = _make_state(
        source_plugin="aws_s3",
        source_options={
            "key": "records/input.csv",
            "format": "csv",
            "schema": {"mode": "observed"},
        },
        outputs=(_make_output(),),
    )

    result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

    assert len(result.findings) == 1
    assert result.findings[0].error_code == "plugin_options_invalid"
    assert "set the 'profile' option" in result.findings[0].message
    assert result.executable_state is state
    assert "profile" not in state.sources["source"].options


def test_canonical_web_validation_maps_non_utf8_s3_key_to_closed_profile_finding() -> None:
    profiles, snapshot = _s3_source_profile_policy_context()
    state = _make_state(
        source_plugin="aws_s3",
        source_options={
            "profile": "demo-input",
            "key": "records/\ud800.csv",
            "format": "csv",
            "schema": {"mode": "observed"},
        },
        outputs=(_make_output(),),
    )
    yaml_generator = MagicMock(spec=YamlGenerator)

    result = validation_module.validate_pipeline(
        state,
        _make_settings(),
        yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        session_id="test-session",
    )

    assert result.is_valid is False
    assert _check(result, "operator_profile_options").passed is False
    assert result.errors[0].error_code == "plugin_options_invalid"
    assert "canonical relative object key" in result.errors[0].message
    assert "\ud800" not in result.errors[0].message
    yaml_generator.generate_yaml.assert_not_called()


def test_canonical_web_validation_binds_real_profiled_s3_bundle_from_authored_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from elspeth.plugins.sources.aws_s3_source import AWSS3Source
    from elspeth.web.composer import yaml_generator as production_yaml_generator

    profiles, snapshot = _s3_source_profile_policy_context()
    state = CompositionState(
        source=SourceSpec(
            plugin="aws_s3",
            on_success="primary",
            options={
                "profile": "demo-input",
                "key": "records/input.csv",
                "format": "csv",
                "schema": {"mode": "observed"},
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="primary",
                plugin="csv",
                options={"path": "outputs/validated.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    instantiated_bundles: list[Any] = []
    real_instantiate = validation_module.instantiate_runtime_plugins

    def capture_real_bundle(runtime_settings: Any, *, plugin_snapshot: PluginAvailabilitySnapshot) -> Any:
        bundle = real_instantiate(runtime_settings, plugin_snapshot=plugin_snapshot)
        instantiated_bundles.append(bundle)
        return bundle

    monkeypatch.setattr(validation_module, "instantiate_runtime_plugins", capture_real_bundle)

    result = validation_module.validate_pipeline(
        state,
        _make_settings(str(tmp_path)),
        production_yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        session_id="test-session",
    )

    assert result.is_valid is True
    assert len(instantiated_bundles) == 1
    source = instantiated_bundles[0].sources["source"]
    assert isinstance(source, AWSS3Source)
    assert source.config == {
        "profile": "demo-input",
        "key": "records/input.csv",
        "format": "csv",
        "schema": {"mode": "observed"},
    }
    assert "operator-private-bucket-marker" not in repr(source.config)


def _bedrock_prompt_policy_context() -> tuple[OperatorProfileRegistry, PluginAvailabilitySnapshot]:
    from elspeth.web.dependencies import create_catalog_service

    settings = WebSettings.model_validate(
        {
            **_make_settings().model_dump(),
            "plugin_allowlist": ["transform:aws_bedrock_prompt_shield"],
            "bedrock_guardrail_profiles": [
                {
                    "alias": "prompt-default",
                    "plugin": "aws_bedrock_prompt_shield",
                    "guardrail_identifier": "privateguardrailmarker",
                    "guardrail_version": "7",
                    "region": "us-east-1",
                }
            ],
        }
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    plugin_id = PluginId("transform", "aws_bedrock_prompt_shield")
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=policy.policy_hash,
        principal_scope="local:alice",
        available=unrestricted.available,
        unavailable=(),
        selected=unrestricted.selected,
        usable_profile_aliases=((plugin_id, ("prompt-default",)),),
        selected_profile_aliases=((plugin_id, "prompt-default"),),
        binding_generation_fingerprint="bedrock-profile-lowering-generation",
    )
    return profiles, snapshot


def test_bedrock_profile_lowering_is_transient_and_keyless() -> None:
    profiles, snapshot = _bedrock_prompt_policy_context()
    state = _make_state(
        nodes=(
            _make_node(
                plugin="aws_bedrock_prompt_shield",
                options={
                    "profile": "prompt-default",
                    "fields": ["prompt"],
                    "schema": {"mode": "observed", "fields": None},
                },
            ),
        ),
        outputs=(_make_output(),),
    )

    result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

    assert result.findings == ()
    authored = state.nodes[0].options
    assert authored["profile"] == "prompt-default"
    assert "guardrail_identifier" not in authored
    executable = result.executable_state.nodes[0].options
    assert executable["guardrail_identifier"] == "privateguardrailmarker"
    assert executable["guardrail_version"] == "7"
    assert executable["region"] == "us-east-1"
    for forbidden in ("access_key", "secret_key", "session_token", "endpoint", "endpoint_url"):
        assert forbidden not in executable


@pytest.mark.parametrize(
    "options",
    [
        {
            "profile": "prompt-default",
            "guardrail_identifier": "attackerprivatemarker",
            "fields": ["prompt"],
            "schema": {"mode": "observed", "fields": None},
        },
        {
            "guardrail_identifier": "attackerprivatemarker",
            "guardrail_version": "9",
            "region": "us-west-2",
            "fields": ["prompt"],
            "schema": {"mode": "observed", "fields": None},
        },
    ],
    ids=("profile-plus-private", "raw-private-only"),
)
def test_bedrock_web_policy_rejects_raw_private_binding_forms(options: dict[str, object]) -> None:
    profiles, snapshot = _bedrock_prompt_policy_context()
    state = _make_state(
        nodes=(_make_node(plugin="aws_bedrock_prompt_shield", options=options),),
        outputs=(_make_output(),),
    )

    result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

    assert result.findings
    assert {finding.stage for finding in result.findings} == {"operator_profile_options"}
    assert "attackerprivatemarker" not in repr(result.findings)


@dataclass
class _FakeYamlGenerator:
    """Small YamlGenerator test double that records the state it rendered."""

    yaml_text: str = "source:\n  plugin: csv_source\n  options: {}"
    rendered_states: list[CompositionState] = field(default_factory=list)

    def generate_yaml(self, state: CompositionState) -> str:
        self.rendered_states.append(state)
        return self.yaml_text


@dataclass
class _FakeSettings:
    gates: tuple[Any, ...] = ()
    coalesce: tuple[Any, ...] = ()
    max_expand_group_width: int | None = None
    landscape: Any = field(default_factory=lambda: SimpleNamespace(export=SimpleNamespace(enabled=False, sink=None)))

    def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
        assert mode == "json"
        return {}


@dataclass
class _FakeSourcePlugin:
    name: str = "source"
    _on_validation_failure: str = "discard"


@dataclass
class _FakeSinkPlugin:
    name: str = "csv"
    _on_write_failure: str = "discard"


@dataclass
class _FakeRuntimeBundle:
    """Runtime bundle shape consumed by validation after plugin instantiation."""

    sources: dict[str, Any] = field(default_factory=lambda: {"source": _FakeSourcePlugin()})
    source_settings_map: dict[str, Any] = field(default_factory=lambda: {"source": object()})
    transforms: tuple[Any, ...] = ()
    sinks: dict[str, Any] = field(default_factory=lambda: {"primary": _FakeSinkPlugin()})
    aggregations: dict[str, Any] = field(default_factory=dict)
    # _audit_safe_plugin_configs (the compiled-id identity swap,
    # elspeth-ba01834a57) walks every bundle component family, so the fake
    # must model the full PluginBundle contract or a profiled snapshot fails
    # the build with AttributeError instead of exercising the swap.
    collectors: dict[str, Any] = field(default_factory=dict)


def _fake_settings() -> _FakeSettings:
    return _FakeSettings()


def _fake_pipeline_config() -> SimpleNamespace:
    return SimpleNamespace()


def _runtime_graph_mock(
    *,
    validation_warnings: tuple[GraphValidationWarning, ...] = (),
    validate_side_effect: Exception | None = None,
    edge_validation_side_effect: Exception | None = None,
) -> MagicMock:
    graph = create_autospec(ExecutionGraph, instance=True)
    graph.validation_warnings = validation_warnings
    graph.validate.side_effect = validate_side_effect
    graph.validate_edge_compatibility.side_effect = edge_validation_side_effect
    graph.get_route_resolution_map.return_value = {}
    graph.get_transform_id_map.return_value = {}
    graph.get_config_gate_id_map.return_value = {}
    graph.get_aggregation_id_map.return_value = {}
    graph.get_coalesce_id_map.return_value = {}
    graph.get_row_union_id_map.return_value = {}
    return cast(MagicMock, graph)


def test_validate_pipeline_public_signature_is_stable_through_boundary_decorator() -> None:
    expected = (
        "(state: 'CompositionState', settings: 'ValidationSettings', yaml_generator: 'YamlGenerator', *, "
        "plugin_snapshot: 'PluginAvailabilitySnapshot', profile_registry: 'OperatorProfileRegistry | None', "
        "catalog: 'CatalogService', secret_service: 'WebSecretResolver | None' = None, "
        "secret_wiring_policy: 'SecretWiringPolicy | None' = None, user_id: 'str | None' = None, "
        "blob_get_metadata: 'Callable[[UUID], BlobRecord | None] | None' = None, "
        "blob_get_content: 'Callable[[UUID], tuple[BlobRecord, bytes]] | None' = None, "
        "allow_pending_interpretation_placeholders: 'bool' = False, session_id: 'str | None' = None, "
        "mcp_root_authority: 'McpConfiguredRootAuthority | None' = None, "
        "deferred_secret_values: 'DeferredSecretValueValidation | None' = None) -> 'ValidationResult'"
    )

    # The single literal comparison IS the whole guarantee: inspect.signature
    # follows __wrapped__, so if the boundary decorator ever broke
    # introspection (lost __wrapped__, interposed an unannotated shim) this
    # resolves to (*args, **kwargs) and fails. A second
    # signature(f) == signature(f.__wrapped__) comparison was removed as a
    # tautology — signature() already resolves through __wrapped__ on both
    # sides, so it could never fail for any functools.wraps decorator.
    assert str(inspect.signature(validation_module.validate_pipeline)) == expected


def test_trained_operator_wrapper_forwards_through_public_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_state()
    settings = _make_settings()
    yaml_generator = _FakeYamlGenerator()
    catalog = create_catalog_service()
    plugin_snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    profile_registry = MagicMock(spec=OperatorProfileRegistry)
    secret_service = FakeSecretService(available_refs=set())

    def blob_get_metadata(_blob_id: object) -> None:
        return None

    expected_result = create_autospec(ValidationResult, instance=True)
    facade = create_autospec(validation_module.validate_pipeline, return_value=expected_result)
    monkeypatch.setattr(validation_module, "validate_pipeline", facade)

    result = validation_module.validate_pipeline_for_trained_operator(
        state,
        settings,
        yaml_generator,
        plugin_snapshot=plugin_snapshot,
        profile_registry=profile_registry,
        catalog=catalog,
        secret_service=secret_service,
        user_id="operator-1",
        blob_get_metadata=blob_get_metadata,
        allow_pending_interpretation_placeholders=True,
        session_id="session-1",
    )

    assert result is expected_result
    facade.assert_called_once_with(
        state,
        settings,
        yaml_generator,
        plugin_snapshot=plugin_snapshot,
        profile_registry=profile_registry,
        catalog=catalog,
        secret_service=secret_service,
        user_id="operator-1",
        blob_get_metadata=blob_get_metadata,
        allow_pending_interpretation_placeholders=True,
        session_id="session-1",
    )


def test_public_facade_resolves_runtime_dependencies_at_call_time() -> None:
    state = _make_state(outputs=(_make_output(),))
    settings = _make_settings()
    yaml_generator = _FakeYamlGenerator("sources: {}\nsinks: {}\n")
    catalog = create_catalog_service()
    plugin_snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    graph = _runtime_graph_mock()

    with (
        patch("elspeth.web.execution.validation.load_settings_from_config_dict", return_value=_fake_settings()) as load_settings,
        patch(
            "elspeth.web.execution.validation.instantiate_runtime_plugins",
            return_value=_FakeRuntimeBundle(),
        ) as instantiate_plugins,
        patch("elspeth.web.execution.validation.build_runtime_graph", return_value=graph) as build_graph,
        patch(
            "elspeth.web.execution.validation.assemble_and_validate_pipeline_config",
            return_value=_fake_pipeline_config(),
        ) as validate_routes,
    ):
        result = validation_module.validate_pipeline(
            state,
            settings,
            yaml_generator,
            plugin_snapshot=plugin_snapshot,
            profile_registry=None,
            catalog=catalog,
            session_id="test-session",
        )

    assert result.is_valid is True
    load_settings.assert_called_once()
    instantiate_plugins.assert_called_once()
    build_graph.assert_called_once()
    validate_routes.assert_called_once()


def test_canonical_web_validation_lowers_profiled_s3_source_before_runtime_construction() -> None:
    profiles, snapshot = _s3_source_profile_policy_context()
    state = _make_state(
        source_plugin="aws_s3",
        source_options={
            "profile": "demo-input",
            "key": "records/input.csv",
            "format": "csv",
            "schema": {"mode": "observed"},
        },
        outputs=(_make_output(),),
    )
    yaml_generator = _FakeYamlGenerator("sources: {}\nsinks: {}\n")
    graph = _runtime_graph_mock()

    with (
        patch("elspeth.web.execution.validation.load_settings_from_config_dict", return_value=_fake_settings()) as load_settings,
        patch(
            "elspeth.web.execution.validation.instantiate_runtime_plugins",
            return_value=_FakeRuntimeBundle(),
        ) as instantiate_plugins,
        patch("elspeth.web.execution.preflight.bind_profiled_s3_source_audit_identities"),
        patch("elspeth.web.execution.validation.build_runtime_graph", return_value=graph),
        patch(
            "elspeth.web.execution.validation.assemble_and_validate_pipeline_config",
            return_value=_fake_pipeline_config(),
        ),
    ):
        result = validation_module.validate_pipeline(
            state,
            _make_settings(),
            yaml_generator,
            plugin_snapshot=snapshot,
            profile_registry=profiles,
            catalog=create_catalog_service(),
            session_id="test-session",
        )

    assert result.is_valid is True
    assert all(check.passed for check in result.checks)
    # Two renders since elspeth-ba01834a57: the runtime YAML from the LOWERED
    # state (private bucket binding), then the compiled-id identity YAML from
    # the AUTHORED state (profile alias only — the private binding must never
    # feed node identity, matching the run path's audit-safe swap).
    assert len(yaml_generator.rendered_states) == 2
    rendered_options = yaml_generator.rendered_states[0].sources["source"].options
    assert rendered_options == {
        "bucket": "operator-private-bucket-marker",
        "key": "incoming/records/input.csv",
        "region_name": "ap-southeast-1",
        "format": "csv",
        "schema": {"mode": "observed"},
    }
    identity_options = yaml_generator.rendered_states[1].sources["source"].options
    assert dict(identity_options) == {
        "profile": "demo-input",
        "key": "records/input.csv",
        "format": "csv",
        "schema": {"mode": "observed"},
    }
    assert "profile" in state.sources["source"].options
    assert "bucket" not in state.sources["source"].options
    load_settings.assert_called_once()
    instantiate_plugins.assert_called_once()


def test_public_facade_resolves_bounded_and_dict_loaders_at_call_time() -> None:
    # The literal "blob_ref"/"inline_content" text sends materialization
    # through its injected bounded loader (it then finds no marker); the
    # runtime phase loads settings through the injected dict loader.
    state = _make_state(outputs=(_make_output(),))
    settings = _make_settings()
    yaml_generator = _FakeYamlGenerator(
        """sources:
  primary:
    plugin: csv
    on_success: primary
    options:
      note: blob_ref inline_content
      api_key:
        secret_ref: MY_KEY
sinks:
  primary:
    plugin: csv
    options: {}
"""
    )
    catalog = create_catalog_service()
    plugin_snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)

    with (
        patch(
            "elspeth.web.execution.validation.load_bounded_pipeline_yaml",
            wraps=validation_module.load_bounded_pipeline_yaml,
        ) as load_yaml,
        patch(
            "elspeth.web.execution.validation.load_settings_from_config_dict",
            side_effect=ValueError("stop after facade dependency capture"),
        ) as load_settings,
    ):
        result = validation_module.validate_pipeline(
            state,
            settings,
            yaml_generator,
            plugin_snapshot=plugin_snapshot,
            profile_registry=None,
            catalog=catalog,
            session_id="test-session",
        )

    assert result.is_valid is False
    load_yaml.assert_called_once()
    load_settings.assert_called_once()


@pytest.mark.parametrize("authored_compartment", [None, "forged"])
def test_web_validation_stamps_operator_export_before_settings_model_load(authored_compartment: str | None) -> None:
    state = _make_state(outputs=(_make_output(),))
    settings = _make_settings().model_copy(update={"compartment_id": "operator-a"})
    yaml_generator = _FakeYamlGenerator(
        "sources:\n  primary:\n    plugin: csv\n    on_success: primary\n    options: {}\nsinks:\n  primary:\n    plugin: csv\n    options: {}\n"
    )
    parsed_config = {
        "sources": {"primary": {"plugin": "csv", "on_success": "primary", "options": {}}},
        "sinks": {"primary": {"plugin": "csv", "options": {}}},
        "landscape": {"export": {"enabled": True, "compartment_id": authored_compartment}},
    }
    catalog = create_catalog_service()

    # No inline-content marker: materialization hands the runtime phase the
    # text alone, and its bounded load is what this patch answers.
    with (
        patch("elspeth.web.execution._rendered_pipeline_yaml.load_bounded_pipeline_yaml", return_value=parsed_config),
        patch(
            "elspeth.web.execution.validation.load_settings_from_config_dict",
            side_effect=ValueError("stop after operator marking"),
        ) as load_settings,
    ):
        result = validation_module.validate_pipeline(
            state,
            settings,
            yaml_generator,
            plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
            profile_registry=None,
            catalog=catalog,
            session_id="test-session",
        )

    assert result.is_valid is False
    assert "stop after operator marking" in result.errors[0].message
    assert load_settings.call_args.args[0]["landscape"]["export"]["compartment_id"] == "operator-a"
    assert parsed_config["landscape"]["export"]["compartment_id"] == authored_compartment


def test_validation_pipeline_delegates_to_injected_impl_with_its_dependencies() -> None:
    """The pipeline threads its captured dependencies into the injected impl
    and converts a PhaseTermination escape into that termination's result —
    the two behaviors ValidationPipeline actually owns."""
    from elspeth.web.execution._validation_model import PhaseTermination
    from elspeth.web.execution._validation_pipeline import ValidationDependencies, ValidationPipeline

    dependencies = ValidationDependencies(
        load_yaml=validation_module.load_bounded_pipeline_yaml,
        load_settings_dict=validation_module.load_settings_from_config_dict,
        instantiate_plugins=validation_module.instantiate_runtime_plugins,
        build_graph=validation_module.build_runtime_graph,
        validate_routes=validation_module.assemble_and_validate_pipeline_config,
    )
    sentinel_result = MagicMock(spec=ValidationResult)
    seen: dict[str, Any] = {}

    def run_impl(*args: Any, **kwargs: Any) -> Any:
        seen["dependencies"] = kwargs["dependencies"]
        raise PhaseTermination(sentinel_result)

    catalog = create_catalog_service()
    result = ValidationPipeline(dependencies, run_impl=run_impl).run(
        _make_state(),
        _make_settings(),
        MagicMock(spec=YamlGenerator),
        plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
        profile_registry=None,
        catalog=catalog,
    )

    assert seen["dependencies"] is dependencies
    assert result is sentinel_result


@dataclass(frozen=True)
class _FakeNodeInfo:
    config: dict[str, Any]


class _ForbiddenExactSourceLookup:
    def __init__(self, message: str) -> None:
        self._message = message
        self.called = False

    def __call__(self) -> None:
        self.called = True
        raise AssertionError(self._message)

    def assert_not_called(self) -> None:
        assert self.called is False


class _EdgeSuggestionGraph:
    """Graph fake for mapping runtime DAG IDs back to composer patch targets."""

    def __init__(
        self,
        *,
        sources: tuple[str, ...],
        node_configs: dict[str, dict[str, Any]],
        transform_id_map: dict[int, str],
        sink_id_map: dict[str, str],
        transform_name_id_map: dict[str, str] | None = None,
        config_gate_id_map: dict[str, str] | None = None,
        aggregation_id_map: dict[str, str] | None = None,
        coalesce_id_map: dict[str, str] | None = None,
        row_union_id_map: dict[str, str] | None = None,
    ) -> None:
        self._sources = sources
        self._node_configs = node_configs
        self._transform_id_map = transform_id_map
        # The name-keyed sibling map is the one diagnostics consume
        # (elspeth-9f21f3c57d); derive it from the positional map's DAG ids
        # when the test does not spell it out, mirroring the builder invariant
        # that ``transform_<name>_<hash>`` embeds the settings name.
        self._transform_name_id_map = transform_name_id_map if transform_name_id_map is not None else {}
        self._sink_id_map = sink_id_map
        self._config_gate_id_map = config_gate_id_map or {}
        self._aggregation_id_map = aggregation_id_map or {}
        self._coalesce_id_map = coalesce_id_map or {}
        self._row_union_id_map = row_union_id_map or {}
        self.get_source = _ForbiddenExactSourceLookup("exact-one source API must not be called")

    def get_sources(self) -> list[str]:
        return list(self._sources)

    def get_node_info(self, node_id: str) -> _FakeNodeInfo:
        return _FakeNodeInfo(config=self._node_configs[node_id])

    def get_transform_id_map(self) -> dict[int, str]:
        return self._transform_id_map

    def get_transform_name_id_map(self) -> dict[str, str]:
        return self._transform_name_id_map

    def get_config_gate_id_map(self) -> dict[str, str]:
        return self._config_gate_id_map

    def get_aggregation_id_map(self) -> dict[str, str]:
        return self._aggregation_id_map

    def get_coalesce_id_map(self) -> dict[str, str]:
        return self._coalesce_id_map

    def get_row_union_id_map(self) -> dict[str, str]:
        return self._row_union_id_map

    def get_sink_id_map(self) -> dict[str, str]:
        return self._sink_id_map


class TestValidatePipelineEmptyComposition:
    """Empty-composition short-circuit at the top of validate_pipeline_for_trained_operator.

    A CompositionState with no source, transforms, or outputs cannot be
    assembled into ElspethSettings — pydantic would otherwise emit a raw
    "2 validation errors for ElspethSettings: source/sinks Field required"
    stack trace leaking the internal model name to a user-facing UI. The
    short-circuit replaces that with a structured ``empty_pipeline`` error.

    This can be reached by a newly created session before the planner has
    authored a source or sink.
    """

    def test_empty_pipeline_returns_structured_error(self) -> None:
        state = _make_state(source_options=None)
        settings = _make_settings()

        result = validate_pipeline_for_trained_operator(state, settings, _FakeYamlGenerator())

        assert result.is_valid is False
        assert len(result.errors) == 1
        err = result.errors[0]
        assert err.error_code == "empty_pipeline"
        # The user-facing message MUST NOT contain pydantic internals.
        assert "ElspethSettings" not in err.message
        assert "Field required" not in err.message
        assert err.suggestion is not None

    def test_empty_pipeline_is_the_only_partial_ledger_shape(self) -> None:
        """The empty-composition result is deliberately EXEMPT from the
        complete-failure-ledger invariant: the 18 checks canonically before
        settings_load never ran, and recording them as passed would
        fabricate evidence. This pin makes the exemption explicit so the
        shape is never mistaken for a ValidationLedger bug — and so a
        future route through the ledger is a conscious contract change."""
        from elspeth.web.execution.schemas import VALIDATION_BLOCKING_CHECK_NAMES

        state = _make_state(source_options=None)

        result = validate_pipeline_for_trained_operator(state, _make_settings(), _FakeYamlGenerator())

        names = [check.name for check in result.checks]
        settings_rank = VALIDATION_BLOCKING_CHECK_NAMES.index("settings_load")
        # Starts AT settings_load — the unrun canonical prefix is absent.
        assert names == list(VALIDATION_BLOCKING_CHECK_NAMES[settings_rank:])
        assert result.checks[0].passed is False
        for skipped in result.checks[1:]:
            assert skipped.passed is False
            assert skipped.outcome_code == CHECK_OUTCOME_SKIPPED_AFTER_FAILURE

    def test_empty_pipeline_skips_pydantic_invocation(self) -> None:
        """The short-circuit returns before any of the engine code paths
        the mocks would intercept — confirms we are NOT relying on
        ``load_settings_from_yaml_string`` raising PydanticValidationError
        to detect this case."""
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            state = _make_state(source_options=None)
            settings = _make_settings()
            result = validate_pipeline_for_trained_operator(state, settings, _FakeYamlGenerator())

        assert result.is_valid is False
        assert result.errors[0].error_code == "empty_pipeline"
        mock_load.assert_not_called()

    def test_source_alone_bypasses_empty_check(self) -> None:
        """A source without outputs is not 'empty' — the user has started
        composing. The empty_pipeline short-circuit must NOT fire; normal
        validation proceeds (here to a mocked plugin failure). The missing-sink
        reframe happens later, at the settings-load catch — see
        TestValidatePipelineMissingPartReframe."""
        state = _make_state()  # default: source set, nodes/outputs empty
        settings = _make_settings()

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict"),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_inst,
        ):
            mock_inst.side_effect = PluginNotFoundError("placeholder")
            mock_yaml = MagicMock(spec=YamlGenerator)
            mock_yaml.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}"
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml)

        assert result.is_valid is False
        assert all(err.error_code != "empty_pipeline" for err in result.errors)


def _elspeth_settings_missing_parts_error(present: set[str]) -> PydanticValidationError:
    """Build a real PydanticValidationError shaped like ElspethSettings
    rejecting missing required top-level parts. ``present`` names the parts to
    supply (each valid), so the omitted parts report ``type == "missing"`` with
    ``loc[0]`` in {"sources", "sinks"} — the exact structure
    ``_reframe_settings_missing_parts`` keys on. A throwaway model with the same
    field names keeps the fixture independent of ElspethSettings' nested plugin
    validation."""

    class _RequiredParts(BaseModel):
        sources: dict[str, Any]
        sinks: dict[str, Any]

    data: dict[str, Any] = {name: {"placeholder": {}} for name in present}
    try:
        _RequiredParts.model_validate(data)
    except PydanticValidationError as exc:
        return exc
    raise AssertionError("expected a validation error for the missing parts")


class TestReframeSettingsMissingParts:
    """`_reframe_settings_missing_parts` maps ElspethSettings 'Field required'
    failures on sources/sinks into novice-register findings — the reframe logic
    behind elspeth-901a404926, over structured ``exc.errors()`` (never str(exc))."""

    def _assert_no_pydantic_leak(self, message: str) -> None:
        assert "ElspethSettings" not in message
        assert "Field required" not in message
        assert "pydantic" not in message.lower()

    def test_missing_sink_only(self) -> None:
        exc = _elspeth_settings_missing_parts_error(present={"sources"})
        reframed = _reframe_settings_missing_parts(exc)
        assert [e.error_code for e in reframed] == ["missing_sink"]
        assert "output step" in reframed[0].message
        assert reframed[0].suggestion is not None
        self._assert_no_pydantic_leak(reframed[0].message)

    def test_missing_source_only(self) -> None:
        exc = _elspeth_settings_missing_parts_error(present={"sinks"})
        reframed = _reframe_settings_missing_parts(exc)
        assert [e.error_code for e in reframed] == ["missing_source"]
        assert "data source" in reframed[0].message
        self._assert_no_pydantic_leak(reframed[0].message)

    def test_both_missing_are_source_before_sink(self) -> None:
        """A lone-transform composition omits both parts; findings must read in
        a stable source-before-sink order regardless of pydantic's ordering."""
        exc = _elspeth_settings_missing_parts_error(present=set())
        reframed = _reframe_settings_missing_parts(exc)
        assert [e.error_code for e in reframed] == ["missing_source", "missing_sink"]

    def test_non_missing_error_is_not_reframed(self) -> None:
        """A non-'missing' settings failure (e.g. a type error) returns [] so
        the caller falls back to str(exc)."""

        class _Model(BaseModel):
            sources: dict[str, Any]
            sinks: dict[str, Any]

        try:
            _Model.model_validate({"sources": "not-a-dict", "sinks": {"x": {}}})
        except PydanticValidationError as exc:
            assert _reframe_settings_missing_parts(exc) == []
        else:
            raise AssertionError("expected a validation error")

    def test_parity_with_real_elspeth_settings(self) -> None:
        """Guard against ElspethSettings field renames: a real missing-parts
        failure of the actual settings model must reframe to both findings —
        confirms the throwaway fixture's ``loc`` structure matches reality."""
        from elspeth.core.config import ElspethSettings

        try:
            ElspethSettings.model_validate({})
        except PydanticValidationError as exc:
            reframed = _reframe_settings_missing_parts(exc)
            assert [e.error_code for e in reframed] == ["missing_source", "missing_sink"]
        else:
            raise AssertionError("expected ElspethSettings to reject an empty config")


class TestValidatePipelineMissingPartReframe:
    """The settings-load catch in validate_pipeline_for_trained_operator routes a missing
    source/sink pydantic failure through the reframe, keeping the raw dump in
    the settings ValidationCheck detail for the engineer read (elspeth-901a404926)."""

    def test_missing_sink_surfaces_reframed_finding_not_raw_dump(self) -> None:
        state = _make_state()  # source present, no output
        mock_yaml = MagicMock(spec=YamlGenerator)
        mock_yaml.generate_yaml.return_value = "sources:\n  source:\n    plugin: csv\n    options: {}"
        exc = _elspeth_settings_missing_parts_error(present={"sources"})

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict", side_effect=exc):
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml)

        assert result.is_valid is False
        assert [e.error_code for e in result.errors] == ["missing_sink"]
        assert "ElspethSettings" not in result.errors[0].message
        assert result.readiness.blockers[0].code == "incomplete_pipeline"
        # The raw dump is retained for the record in the settings check detail.
        settings_check = _check(result, _CHECK_SETTINGS)
        assert "Field required" in settings_check.detail

    def test_other_settings_error_still_surfaces_raw_message(self) -> None:
        """A non-missing-part settings failure keeps its str(exc) message and
        the settings_load readiness code (unchanged behaviour)."""
        state = _make_state()
        mock_yaml = MagicMock(spec=YamlGenerator)
        mock_yaml.generate_yaml.return_value = "sources:\n  source:\n    plugin: csv\n    options: {}"

        with patch(
            "elspeth.web.execution.validation.load_settings_from_config_dict",
            side_effect=ValueError("some other settings problem"),
        ):
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml)

        assert result.is_valid is False
        assert result.errors[0].error_code is None
        assert "some other settings problem" in result.errors[0].message
        assert result.readiness.blockers[0].code == "settings_load"


class TestValidatePipelinePathAllowlist:
    """C3/S2: Source path allowlist check — defense-in-depth."""

    @pytest.mark.parametrize(
        "state",
        [
            _make_state(source_options={"path": "/outside/source.csv"}),
            _make_state(
                source_options={},
                outputs=(_make_output(options={"path": "/outside/sink.csv"}),),
            ),
            _make_state(
                source_options={},
                # The nested gate is option-shaped (keys on provider_config,
                # never on the plugin name), so an installed transform carries
                # the subject now that no shipped plugin declares provider_config.
                nodes=(_make_node(options={"provider_config": {"persist_directory": "/outside/index"}}),),
            ),
        ],
        ids=("source-path", "sink-path", "nested-transform-persist-directory"),
    )
    def test_path_failure_preserves_complete_ordered_ledger(self, state: CompositionState) -> None:
        result = validate_pipeline_for_trained_operator(state, _make_settings(), _FakeYamlGenerator())

        assert result.is_valid is False
        _assert_complete_failure_ledger(result, "path_allowlist")

    def test_path_within_blobs_passes(self) -> None:
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/data.csv"},
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        # B11: path check is always recorded — verify it passed
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_path_outside_blobs_blocked(self) -> None:
        state = _make_state(
            source_options={"path": "/etc/passwd"},
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id=None)
        assert result.is_valid is False
        assert _check(result, "path_allowlist").passed is False
        assert any("Path traversal" in e.message for e in result.errors)

    def test_second_named_source_path_outside_blobs_blocked(self) -> None:
        state = CompositionState(
            source=None,
            sources={
                "orders": _make_source({"path": "/tmp/test_data/blobs/test-session/orders.csv"}),
                "refunds": _make_source({"path": "/etc/passwd"}),
            },
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = _FakeYamlGenerator()

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "path_allowlist").passed is False
        assert any(error.component_id == "source:refunds" and "refunds" in error.message for error in result.errors)

    def test_path_traversal_via_dotdot_blocked(self) -> None:
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/../../secret.csv"},
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False

    def test_no_path_option_records_skipped_check(self) -> None:
        """B11 fix: path allowlist check is always recorded, even when skipped."""
        state = _make_state(source_options={})
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        # B11: check IS recorded with passed=True and "skipped" detail
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True
        assert "skipped" in path_check.detail.lower()


class TestValidatePipelineWebFetchNetworkPolicy:
    """Web-authored fetch transforms must not widen SSRF allowlists."""

    @staticmethod
    def _web_scrape_options(allowed_hosts: object = "public_only") -> dict[str, object]:
        return {
            "schema": {"mode": "fixed", "fields": ["url: str"]},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "http": {
                "abuse_contact": "ops@somecompany.gov.au",
                "scraping_reason": "User-authorised public web fetch",
                "allowed_hosts": allowed_hosts,
            },
        }

    @staticmethod
    def _blob_fetch_options(allowed_hosts: object = "public_only") -> dict[str, object]:
        return {
            "schema": {"mode": "fixed", "fields": ["url: str"]},
            "url_field": "url",
            "http": {
                "abuse_contact": "ops@somecompany.gov.au",
                "fetch_reason": "User-authorised public file fetch",
                "allowed_hosts": allowed_hosts,
            },
        }

    def test_web_scrape_allow_private_rejected_before_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options=self._web_scrape_options("allow_private"),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is False
        assert result.errors[0].component_id == "test_node"
        assert result.errors[0].error_code == "web_scrape_private_network_not_allowed"
        assert "allow_private" in result.errors[0].message
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_web_user_named_trained_operator_is_not_exempt_from_network_policy(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options=self._web_scrape_options("allow_private"),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(
                state,
                _make_settings(),
                mock_yaml_gen,
                principal_scope="local:trained-operator",
            )

        assert _check(result, "web_scrape_network_policy").passed is False
        assert result.errors[0].error_code == "web_scrape_private_network_not_allowed"
        mock_yaml_gen.generate_yaml.assert_not_called()

    @pytest.mark.parametrize("plugin", ["web_scrape", "blob_fetch"])
    def test_trained_operator_private_network_allowlist_is_exempt_from_web_policy(self, plugin: str) -> None:
        options = self._web_scrape_options("allow_private") if plugin == "web_scrape" else self._blob_fetch_options("allow_private")
        state = _make_state(
            nodes=(_make_node(plugin=plugin, options=options),),
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml_gen)

        assert _check(result, "web_scrape_network_policy").passed is True
        assert "trained-operator" in _check(result, "web_scrape_network_policy").detail
        assert all(
            error.error_code not in {"web_scrape_private_network_not_allowed", "web_fetch_private_network_not_allowed"}
            for error in result.errors
        )
        mock_load.assert_called_once()

    def test_blob_fetch_allow_private_rejected_before_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="blob_fetch",
                    options=self._blob_fetch_options("allow_private"),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is False
        assert result.errors[0].component_id == "test_node"
        assert result.errors[0].error_code == "web_fetch_private_network_not_allowed"
        assert "blob_fetch.http.allowed_hosts" in result.errors[0].message
        assert "allow_private" in result.errors[0].message
        mock_yaml_gen.generate_yaml.assert_not_called()

    @pytest.mark.parametrize(
        ("field", "value", "expected_fragment"),
        [
            ("timeout", 86400, "blob_fetch.http.timeout=86400"),
            ("timeout", 86400.0, "blob_fetch.http.timeout=86400"),
            ("timeout", "86400", "blob_fetch.http.timeout=86400"),
            ("max_body_bytes", 1024 * 1024 * 1024 * 1024, "blob_fetch.http.max_body_bytes"),
            ("max_body_bytes", float(1024 * 1024 * 1024 * 1024), "blob_fetch.http.max_body_bytes"),
            ("max_body_bytes", str(1024 * 1024 * 1024 * 1024), "blob_fetch.http.max_body_bytes"),
        ],
    )
    def test_blob_fetch_large_resource_limits_rejected_before_yaml_generation(
        self,
        field: str,
        value: object,
        expected_fragment: str,
    ) -> None:
        options = self._blob_fetch_options()
        http = cast(dict[str, object], options["http"])
        http[field] = value
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="blob_fetch",
                    options=options,
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is True
        assert _check(result, "web_fetch_resource_policy").passed is False
        assert {error.error_code for error in result.errors} == {"web_fetch_resource_limit_exceeded"}
        assert expected_fragment in result.errors[0].message
        assert result.readiness.blockers[0].code == "web_fetch_resource_policy"
        mock_yaml_gen.generate_yaml.assert_not_called()

    @pytest.mark.parametrize(
        ("http_options", "expected_fragment"),
        [
            ("not-an-http-mapping", "blob_fetch.http must be a mapping"),
            ({"timeout": "not-an-integer"}, "blob_fetch.http.timeout must be an integer"),
            ({"max_body_bytes": "not-an-integer"}, "blob_fetch.http.max_body_bytes must be an integer"),
        ],
    )
    def test_blob_fetch_invalid_resource_config_rejected_before_yaml_generation(
        self,
        http_options: object,
        expected_fragment: str,
    ) -> None:
        options = self._blob_fetch_options()
        options["http"] = http_options
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="blob_fetch",
                    options=options,
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, _make_settings(), mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is True
        assert _check(result, "web_fetch_resource_policy").passed is False
        assert {error.error_code for error in result.errors} == {"web_fetch_resource_config_invalid"}
        assert expected_fragment in result.errors[0].message
        assert result.readiness.execution_ready is False
        assert result.readiness.blockers[0].code == "web_fetch_resource_policy"
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_blob_fetch_default_resource_limits_allowed_to_reach_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="blob_fetch",
                    options=self._blob_fetch_options(),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is True
        assert _check(result, "web_fetch_resource_policy").passed is True
        mock_yaml_gen.generate_yaml.assert_called_once()

    def test_trained_operator_blob_fetch_is_exempt_from_web_resource_limits(self) -> None:
        options = self._blob_fetch_options()
        http = cast(dict[str, object], options["http"])
        http["timeout"] = "86400"
        http["max_body_bytes"] = str(1024 * 1024 * 1024 * 1024)
        state = _make_state(
            nodes=(_make_node(plugin="blob_fetch", options=options),),
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml_gen)

        assert _check(result, "web_scrape_network_policy").passed is True
        assert _check(result, "web_fetch_resource_policy").passed is True
        assert all(error.error_code != "web_fetch_resource_limit_exceeded" for error in result.errors)
        mock_load.assert_called_once()

    def test_web_scrape_explicit_cidr_allowlist_rejected_before_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options=self._web_scrape_options(["10.0.0.0/8"]),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is False
        assert result.errors[0].error_code == "web_scrape_private_network_not_allowed"
        assert "CIDR" in result.errors[0].message
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_web_scrape_failure_skips_later_llm_and_storage_policy_checks(self) -> None:
        # Regression: the LLM and storage policy checks
        # must NOT be reported as passed when web_scrape_network_policy (declared
        # earlier) fails in the contract order. They previously executed
        # before web_scrape in code, so their pass records were already emitted and the
        # skipped-after-failure record was suppressed — the trail then showed a
        # later-declared gate passing under an earlier-declared failure.
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options=self._web_scrape_options(["10.0.0.0/8"]),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "web_scrape_network_policy").passed is False
        for later_check in (
            "llm_base_url_policy",
            "llm_tracing_policy",
            "aws_s3_endpoint_url_policy",
        ):
            check = _check(result, later_check)
            assert check.passed is False, f"{later_check} must not pass after an earlier gate failed"
            assert check.outcome_code == CHECK_OUTCOME_SKIPPED_AFTER_FAILURE

    def test_web_scrape_public_only_allowed_to_reach_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options=self._web_scrape_options("public_only"),
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}\n"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert _check(result, "web_scrape_network_policy").passed is True
        assert all(error.error_code != "web_scrape_private_network_not_allowed" for error in result.errors)
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)


class TestWebLlmBaseUrlPolicyHelper:
    """Unit coverage for the web-authored OpenRouter base_url policy helper."""

    def test_unset_base_url_is_allowed(self) -> None:
        from elspeth.web.provider_config_policy import web_llm_base_url_policy_error

        assert web_llm_base_url_policy_error({"model": "openai/gpt-4o"}) is None

    def test_canonical_base_url_is_allowed_with_or_without_trailing_slash(self) -> None:
        from elspeth.plugins.transforms.llm.providers.openrouter import OPENROUTER_BASE_URL
        from elspeth.web.provider_config_policy import web_llm_base_url_policy_error

        assert web_llm_base_url_policy_error({"base_url": OPENROUTER_BASE_URL}) is None
        assert web_llm_base_url_policy_error({"base_url": OPENROUTER_BASE_URL + "/"}) is None

    def test_http_loopback_base_url_is_blocked(self) -> None:
        # The reviewer's finding: loopback HTTP turns a web-authored config into
        # a credential-egress / SSRF path.
        from elspeth.web.provider_config_policy import web_llm_base_url_policy_error

        assert web_llm_base_url_policy_error({"base_url": "http://127.0.0.1:8199/v1"}) is not None
        assert web_llm_base_url_policy_error({"base_url": "http://localhost/v1"}) is not None

    def test_arbitrary_https_host_is_blocked(self) -> None:
        # Superset of the loopback finding: an HTTPS host the author controls
        # would still exfiltrate the server-held bearer credential.
        from elspeth.web.provider_config_policy import web_llm_base_url_policy_error

        assert web_llm_base_url_policy_error({"base_url": "https://evil.example.com/v1"}) is not None
        assert web_llm_base_url_policy_error({"base_url": "https://10.0.0.5/v1"}) is not None


class TestValidatePipelineLlmBaseUrlPolicy:
    """Web-authored OpenRouter LLM nodes may not override base_url (credential egress)."""

    @staticmethod
    def _llm_options(base_url: object | None = None) -> dict[str, object]:
        # No ``model`` — that would stage an llm_model_choice interpretation
        # review (gate #6) which fires before the base_url gate (#10). The
        # base_url gate inspects only base_url, so a model is irrelevant here.
        options: dict[str, object] = {}
        if base_url is not None:
            options["base_url"] = base_url
        return options

    def test_loopback_base_url_rejected_before_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(_make_node(plugin="llm", options=self._llm_options("http://127.0.0.1:8199/v1")),),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "llm_base_url_policy").passed is False
        assert result.errors[0].component_id == "test_node"
        assert result.errors[0].error_code == "llm_base_url_not_allowed"

    def test_arbitrary_https_base_url_rejected_before_yaml_generation(self) -> None:
        state = _make_state(
            nodes=(_make_node(plugin="llm", options=self._llm_options("https://evil.example.com/v1")),),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "llm_base_url_policy").passed is False
        assert result.errors[0].error_code == "llm_base_url_not_allowed"

    def test_canonical_base_url_passes_gate_and_reaches_yaml_generation(self) -> None:
        from elspeth.plugins.transforms.llm.providers.openrouter import OPENROUTER_BASE_URL

        state = _make_state(
            nodes=(_make_node(plugin="llm", options=self._llm_options(OPENROUTER_BASE_URL)),),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert _check(result, "llm_base_url_policy").passed is True
        assert all(error.error_code != "llm_base_url_not_allowed" for error in result.errors)
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)

    def test_unset_base_url_passes_gate(self) -> None:
        state = _make_state(
            nodes=(_make_node(plugin="llm", options=self._llm_options(None)),),
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert _check(result, "llm_base_url_policy").passed is True
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)


class TestValidatePipelineLlmTracingPolicy:
    """Web-authored LLM nodes may not configure provider tracing egress."""

    def test_tracing_rejected_without_operator_profiles_before_yaml_or_plugins(self) -> None:
        from elspeth.web.dependencies import create_catalog_service

        unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
        snapshot = PluginAvailabilitySnapshot.create(
            policy_hash="tracing-policy",
            principal_scope="local:alice",
            available=unrestricted.available,
            unavailable=(),
            selected=unrestricted.selected,
            usable_profile_aliases=(),
            selected_profile_aliases=(),
            binding_generation_fingerprint="tracing-policy-generation",
        )
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={
                        "tracing": {
                            "provider": "langfuse",
                            "host": "https://credential-canary.attacker.invalid",
                            "secret_key": {"secret_ref": "LANGFUSE_SECRET_KEY"},
                        }
                    },
                ),
            ),
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with (
            patch(
                "elspeth.web.execution.validation.load_settings_from_config_dict",
                side_effect=ValueError("settings stop"),
            ) as mock_load,
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate,
        ):
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                mock_yaml_gen,
                plugin_snapshot=snapshot,
            )

        assert result.is_valid is False
        assert _check(result, "llm_tracing_policy").passed is False
        assert result.errors[0].error_code == "llm_tracing_not_allowed"
        assert "credential-canary" not in result.errors[0].message
        assert "LANGFUSE_SECRET_KEY" not in result.errors[0].message
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)
        mock_load.assert_not_called()
        mock_instantiate.assert_not_called()


class TestValidatePipelineAwsS3EndpointUrlPolicy:
    """Web-authored AWS S3 sources and sinks may not override endpoint_url."""

    _ENDPOINT_SENTINEL = "https://credential-canary.attacker.invalid/private"

    @pytest.mark.parametrize("component", ["source", "sink"])
    def test_trained_operator_aws_s3_endpoint_url_is_exempt_from_web_policy(self, component: str) -> None:
        endpoint_options = {"endpoint_url": "https://minio.operator.invalid"}
        state = (
            _make_state(
                source_plugin="aws_s3",
                source_options=endpoint_options,
                outputs=(_make_output(name="results"),),
            )
            if component == "source"
            else _make_state(
                outputs=(_make_output(name="archive", plugin="aws_s3", options=endpoint_options),),
            )
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml_gen)

        assert _check(result, "aws_s3_endpoint_url_policy").passed is True
        assert "trained-operator" in _check(result, "aws_s3_endpoint_url_policy").detail
        assert all(error.error_code != "aws_s3_endpoint_url_not_allowed" for error in result.errors)
        mock_load.assert_called_once()

    def test_profiled_aws_s3_source_endpoint_url_is_blocked_before_materialization(self) -> None:
        profiles, snapshot = _s3_source_profile_policy_context()
        state = _make_state(
            source_plugin="aws_s3",
            source_options={
                "profile": "demo-input",
                "key": "records/input.csv",
                "schema": {"mode": "observed"},
                "endpoint_url": self._ENDPOINT_SENTINEL,
            },
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load,
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate,
        ):
            result = validation_module.validate_pipeline(
                state,
                settings,
                mock_yaml_gen,
                plugin_snapshot=snapshot,
                profile_registry=profiles,
                catalog=create_catalog_service(),
                session_id="test-session",
            )

        assert result.is_valid is False
        assert _check(result, "operator_profile_options").passed is False
        assert result.errors[0].error_code == "aws_s3_endpoint_url_not_allowed"
        assert result.errors[0].component_id == "source"
        assert result.errors[0].component_type == "source"
        assert "may not set endpoint_url" in result.errors[0].message
        assert self._ENDPOINT_SENTINEL not in result.errors[0].message
        assert result.readiness.execution_ready is False
        assert result.readiness.blockers[0].code == "aws_s3_endpoint_url_not_allowed"
        assert result.readiness.blockers[0].component_id == "source"
        mock_yaml_gen.generate_yaml.assert_not_called()
        mock_load.assert_not_called()
        mock_instantiate.assert_not_called()

    def test_aws_s3_sink_endpoint_url_is_blocked_before_settings_or_plugins(self) -> None:
        state = _make_state(
            outputs=(
                _make_output(
                    name="archive",
                    plugin="aws_s3",
                    options={"endpoint_url": self._ENDPOINT_SENTINEL},
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load,
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate,
        ):
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "aws_s3_endpoint_url_policy").passed is False
        assert result.errors[0].error_code == "aws_s3_endpoint_url_not_allowed"
        assert result.errors[0].component_id == "archive"
        assert result.errors[0].component_type == "sink"
        assert result.readiness.execution_ready is False
        assert result.readiness.blockers[0].code == "aws_s3_endpoint_url_policy"
        assert result.readiness.blockers[0].component_id == "archive"
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)
        mock_load.assert_not_called()
        mock_instantiate.assert_not_called()

    @pytest.mark.parametrize("source_options", [{}, {"endpoint_url": None}], ids=("omitted", "null-endpoint"))
    def test_aws_s3_source_requires_a_configured_operator_profile(self, source_options: dict[str, object]) -> None:
        state = _make_state(
            source_plugin="aws_s3",
            source_options=source_options,
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load,
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate,
        ):
            result = validate_pipeline_for_web_principal(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "operator_profile_options").passed is False
        assert result.errors[0].error_code == "profile_unavailable"
        assert "operator profile" in result.errors[0].message
        assert result.errors[0].component_id == "source"
        assert result.readiness.blockers[0].code == "profile_unavailable"
        mock_yaml_gen.generate_yaml.assert_not_called()
        mock_load.assert_not_called()
        mock_instantiate.assert_not_called()

    @pytest.mark.parametrize("endpoint_options", [{}, {"endpoint_url": None}])
    def test_trained_operator_aws_s3_source_is_exempt_from_web_source_policy(
        self,
        endpoint_options: dict[str, object],
    ) -> None:
        state = _make_state(
            source_plugin="aws_s3",
            source_options=endpoint_options,
            outputs=(_make_output(name="results"),),
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml_gen)

        assert _check(result, "aws_s3_endpoint_url_policy").passed is True
        assert _check(result, "aws_s3_source_policy").passed is True
        assert all(error.error_code != "aws_s3_source_profile_required" for error in result.errors)
        mock_load.assert_called_once()

    @pytest.mark.parametrize("endpoint_options", [{}, {"endpoint_url": None}])
    def test_aws_s3_sink_omitted_or_null_endpoint_url_passes_policy(
        self,
        endpoint_options: dict[str, object],
    ) -> None:
        source_plugin = "csv"
        source_options: dict[str, object] = {}
        output_plugin = "aws_s3"
        output_options = endpoint_options
        state = _make_state(
            source_plugin=source_plugin,
            source_options=source_options,
            outputs=(_make_output(name="results", plugin=output_plugin, options=output_options),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load,
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate,
        ):
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert _check(result, "aws_s3_endpoint_url_policy").passed is True
        assert all(error.error_code != "aws_s3_endpoint_url_not_allowed" for error in result.errors)
        mock_load.assert_called_once()
        mock_instantiate.assert_not_called()

    def test_aws_s3_endpoint_url_is_redacted_from_all_validation_surfaces(self) -> None:
        profiles, snapshot = _s3_source_profile_policy_context()
        state = _make_state(
            source_plugin="aws_s3",
            source_options={
                "profile": "demo-input",
                "key": "records/input.csv",
                "schema": {"mode": "observed"},
                "endpoint_url": self._ENDPOINT_SENTINEL,
            },
            outputs=(_make_output(name="results"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        with capture_logs() as logs:
            result = validation_module.validate_pipeline(
                state,
                settings,
                mock_yaml_gen,
                plugin_snapshot=snapshot,
                profile_registry=profiles,
                catalog=create_catalog_service(),
                session_id="test-session",
            )

        assert result.errors[0].error_code == "aws_s3_endpoint_url_not_allowed"
        assert "may not set endpoint_url" in result.errors[0].message
        serialized_surfaces = (
            result.model_dump_json(),
            repr(result.checks),
            repr(result.errors),
            repr(result.readiness),
            str(result),
            repr(result),
            repr(logs),
        )
        assert all(self._ENDPOINT_SENTINEL not in surface for surface in serialized_surfaces)


class TestValidatePipelineBatchTransformOptions:
    """ADR-013 composer/runtime agreement for batch-aware transform options."""

    def test_required_input_fields_returns_structured_validation_error(self) -> None:
        source = SourceSpec(
            plugin="csv",
            on_success="agg1",
            options={"schema": {"mode": "fixed", "fields": ["amount: float"]}},
            on_validation_failure="discard",
        )
        agg = NodeSpec(
            id="agg1",
            node_type="aggregation",
            plugin="batch_stats",
            input="agg1",
            on_success="primary",
            on_error="discard",
            options={
                "schema": {"mode": "observed"},
                "value_field": "amount",
                "required_input_fields": ["amount"],
            },
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = CompositionState(
            source=source,
            nodes=(agg,),
            edges=(),
            outputs=(_make_output({"schema": {"mode": "observed"}}),),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "batch_transform_options").passed is False
        messages = "\n".join(error.message for error in result.errors)
        assert "required_input_fields" in messages
        assert "batch-aware" in messages
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_batch_replicate_plain_transform_returns_structured_validation_error(self) -> None:
        source = SourceSpec(
            plugin="csv",
            on_success="replicate_in",
            options={"schema": {"mode": "fixed", "fields": ["region: str"]}},
            on_validation_failure="discard",
        )
        replicate = NodeSpec(
            id="replicate",
            node_type="transform",
            plugin="batch_replicate",
            input="replicate_in",
            on_success="primary",
            on_error="discard",
            options={
                "schema": {"mode": "observed"},
                "replications": [
                    {"source_field": "region", "output_field": "region_copy"},
                ],
            },
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = CompositionState(
            source=source,
            nodes=(replicate,),
            edges=(),
            outputs=(_make_output({"schema": {"mode": "observed"}}),),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}\n"

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "batch_transform_options").passed is False
        messages = "\n".join(error.message for error in result.errors)
        assert "batch_replicate" in messages
        assert "aggregation" in messages
        assert "output_mode: transform" in messages
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_batch_distribution_profile_rejects_string_value_field_before_runtime(self, tmp_path: Path) -> None:
        source_csv = tmp_path / "blobs" / "test-session" / "barriers.csv"
        source_csv.parent.mkdir(parents=True)
        source_csv.write_text("community,wave,financial_barrier\nwest,one,2\n", encoding="utf-8")
        (tmp_path / "outputs").mkdir()
        source = SourceSpec(
            plugin="csv",
            on_success="profile_in",
            options={
                "path": str(source_csv),
                "schema": {
                    "mode": "fixed",
                    "fields": [
                        "community: str",
                        "wave: str",
                        "financial_barrier: str",
                    ],
                },
            },
            on_validation_failure="discard",
        )
        profile = NodeSpec(
            id="profile_barriers",
            node_type="aggregation",
            plugin="batch_distribution_profile",
            input="profile_in",
            trigger={"count": 2},
            output_mode="transform",
            on_success="primary",
            on_error="discard",
            options={
                "schema": {"mode": "observed"},
                "value_field": "financial_barrier",
                "group_by": "community",
            },
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = CompositionState(
            source=source,
            nodes=(profile,),
            edges=(),
            outputs=(_make_output({"path": "outputs/profile.csv", "schema": {"mode": "observed"}}),),
            metadata=PipelineMetadata(),
            version=1,
        )
        (advice,) = [error for error in state.validate().errors if error.error_code == "batch_value_field_not_numeric"]
        assert advice.component == "node:profile_barriers"
        assert "batch_distribution_profile.value_field" in advice.message
        assert "numeric-only" in advice.message and "financial_barrier" in advice.message
        assert "upstream declares type str" in advice.message and "batch_top_k" in advice.message

        settings = _make_settings(data_dir=str(tmp_path))
        result = validate_pipeline_for_trained_operator(state, settings, yaml_generator_module)
        assert result.is_valid is False
        _assert_complete_failure_ledger(result, "graph_structure")
        (error,) = result.errors
        assert error.component_id == profile.id
        assert "profile_barriers" in error.message and "financial_barrier" in error.message
        assert "consumer requires 'int or float', producer emits 'str'" in error.message

        numeric = replace(
            source,
            options={**source.options, "schema": {"mode": "fixed", "fields": ["community: str", "wave: str", "financial_barrier: float"]}},
        )
        control = validate_pipeline_for_trained_operator(state.with_source(numeric), settings, yaml_generator_module)
        assert control.is_valid, control.errors
        assert _check(control, "schema_compatibility").passed


class TestValidatePipelinePendingInterpretationPlaceholders:
    """Runtime preflight must distinguish composer authoring from execution."""

    def test_materialized_yaml_and_authored_advisory_use_distinct_states(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={"prompt_template": "Rate how {{ interpretation: cool }} this row is."},
                ),
            )
        )
        yaml_generator = _FakeYamlGenerator()
        graph = _runtime_graph_mock()

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", return_value=_fake_settings()),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins", return_value=_FakeRuntimeBundle()),
            patch("elspeth.web.execution.validation.build_runtime_graph", return_value=graph),
            patch(
                "elspeth.web.execution.validation.assemble_and_validate_pipeline_config",
                return_value=_fake_pipeline_config(),
            ),
            patch("elspeth.web.execution.validation._find_identity_node_advisories", return_value=[]) as identity_advisories,
            patch("elspeth.web.execution.validation._find_static_llm_prompt_advisories", return_value=[]) as static_prompt_advisories,
        ):
            result = validate_pipeline_for_trained_operator(
                state,
                _make_settings(),
                yaml_generator,
                allow_pending_interpretation_placeholders=True,
            )

        assert result.is_valid is True
        materialized_state = yaml_generator.rendered_states[0]
        assert materialized_state.nodes[0].options["prompt_template"] == "Rate how pending interpretation this row is."
        assert materialized_state != state

        diagnostic_state = identity_advisories.call_args.args[0]
        assert diagnostic_state == state
        assert diagnostic_state.nodes[0].options["prompt_template"] == "Rate how {{ interpretation: cool }} this row is."

        # The static-prompt advisory is the one finder whose subject
        # (prompt_template) materialization rewrites, so pin its input too:
        # it must read the authored state, never the masked/rendered one.
        static_state = static_prompt_advisories.call_args.args[0]
        assert static_state == state
        assert static_state.nodes[0].options["prompt_template"] == "Rate how {{ interpretation: cool }} this row is."

    def test_pending_structured_interpretation_returns_typed_readiness(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={
                        "prompt_template": "Rate pending interpretation: {{ row.text }}",
                        PROMPT_TEMPLATE_PARTS_KEY: [
                            {"kind": "text", "text": "Rate "},
                            {"kind": "interpretation_ref", "requirement_id": "coolness"},
                            {"kind": "text", "text": ": {{ row.text }}"},
                        ],
                        INTERPRETATION_REQUIREMENTS_KEY: [
                            {
                                "id": "coolness",
                                "kind": "vague_term",
                                "user_term": "coolness",
                                "status": "pending",
                                "draft": "well-designed and useful",
                                "event_id": "event-1",
                                "accepted_value": None,
                                "accepted_artifact_hash": None,
                                "resolved_prompt_template_hash": None,
                            }
                        ],
                    },
                ),
            )
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert len(result.errors) == 2
        assert result.errors[0].error_code == "interpretation_review_pending"
        assert result.errors[1].error_code == "interpretation_review_pending"
        assert "Invalid Jinja2 template" not in result.errors[0].message
        assert result.readiness.authoring_valid is True
        assert result.readiness.execution_ready is False
        assert result.readiness.completion_ready is True
        assert result.readiness.blockers[0].code == "interpretation_review_pending"
        assert result.readiness.blockers[0].component_id is None
        assert result.readiness.blockers[0].component_type is None
        assert "llm_prompt_template:test_node" in result.readiness.blockers[0].detail
        assert "vague_term" in result.errors[0].message
        assert "transform 'test_node'" in result.errors[0].message
        assert "llm_prompt_template" in result.errors[1].message
        assert "llm_prompt_template:test_node" in result.errors[1].message
        mock_yaml_gen.generate_yaml.assert_not_called()

    @staticmethod
    def _multi_query_llm_state() -> CompositionState:
        """A multi-query llm node whose llm_prompt_template review is RESOLVED with the prompt-surface anchor."""
        from elspeth.web.interpretation_state import prompt_review_anchor_hash_from_options, prompt_review_draft_from_options

        prompt_template = "Answer the question about the colour {{ row.colour }}."
        options: dict[str, Any] = {
            "prompt_template": prompt_template,
            "queries": {
                "good_pair": {"input_fields": {"colour": "colour"}, "template": "What colour pairs with {{ row.colour }}?"},
                "hex_code": {"input_fields": {"colour": "colour"}, "template": "What is the hex code of {{ row.colour }}?"},
            },
        }
        surface_anchor = prompt_review_anchor_hash_from_options(options)
        surface_draft = prompt_review_draft_from_options(options)
        assert surface_anchor is not None
        assert surface_draft is not None
        options[INTERPRETATION_REQUIREMENTS_KEY] = [
            {
                "id": "prompt_template_review:test_node",
                "kind": "llm_prompt_template",
                "user_term": "llm_prompt_template:test_node",
                "status": "resolved",
                "draft": surface_draft,
                "event_id": "evt-prompt",
                "accepted_value": surface_draft,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": surface_anchor,
            }
        ]
        return _make_state(nodes=(_make_node(plugin="llm", options=options),))

    def test_resolved_surface_anchored_multi_query_prompt_review_is_not_a_readiness_blocker(self) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"

        result = validate_pipeline_for_trained_operator(self._multi_query_llm_state(), _make_settings(), mock_yaml_gen)

        assert [blocker for blocker in result.readiness.blockers if blocker.code == "interpretation_review_pending"] == []
        assert all(error.error_code != "interpretation_review_pending" for error in result.errors)
        # The interpretation-review phase passed: validation went on to generate YAML.
        mock_yaml_gen.generate_yaml.assert_called_once()

    def test_pending_invented_source_review_returns_source_readiness(self) -> None:
        state = _make_state(
            source_options={
                SOURCE_AUTHORING_KEY: {
                    "modality": "llm_generated",
                    "content_hash": "a" * 64,
                    "review_event_id": None,
                    "resolved_kind": None,
                },
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": "source-urls",
                        "kind": "invented_source",
                        "user_term": "inline_source_url_list",
                        "status": "pending",
                        "draft": "https://example.gov.au",
                        "event_id": None,
                        "accepted_value": None,
                        "accepted_artifact_hash": None,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            }
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert result.errors[0].error_code == "interpretation_review_pending"
        assert result.errors[0].component_id == "source"
        assert result.errors[0].component_type == "source"
        assert "invented_source" in result.errors[0].message
        assert "source 'source'" in result.errors[0].message
        assert result.readiness.blockers[0].component_id == "source"
        assert result.readiness.blockers[0].component_type == "source"
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_pending_named_invented_source_review_returns_named_source_readiness(self) -> None:
        options = {
            SOURCE_AUTHORING_KEY: {
                "modality": "llm_generated",
                "content_hash": "a" * 64,
                "review_event_id": None,
                "resolved_kind": None,
            },
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": "source-rows",
                    "kind": "invented_source",
                    "user_term": "inline_source_data",
                    "status": "pending",
                    "draft": "generated rows",
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        }
        state = CompositionState(
            sources={"orders": _make_source(options)},
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        result = validate_pipeline_for_trained_operator(state, _make_settings(), mock_yaml_gen)

        assert result.is_valid is False
        assert result.errors[0].error_code == "interpretation_review_pending"
        assert result.errors[0].component_id == "source:orders"
        assert result.errors[0].component_type == "source"
        assert result.readiness.blockers[0].component_id == "source:orders"
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_resolved_invented_source_drift_returns_source_readiness(self) -> None:
        """elspeth-5a94855935: a RESOLVED invented_source whose
        accepted_artifact_hash drifted from the current source content_hash is a
        readiness blocker, NOT an uncaught ValueError that escapes
        validate_pipeline_for_trained_operator as an HTTP 500."""
        state = _make_state(
            source_options={
                SOURCE_AUTHORING_KEY: {
                    "modality": "llm_generated",
                    "content_hash": "a" * 64,
                    "review_event_id": "event-1",
                    "resolved_kind": "invented_source",
                },
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": "source-urls",
                        "kind": "invented_source",
                        "user_term": "inline_source_url_list",
                        "status": "resolved",
                        "draft": "https://example.gov.au",
                        "event_id": "event-1",
                        "accepted_value": "accepted source artifact",
                        "accepted_artifact_hash": "b" * 64,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            }
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert result.errors[0].error_code == "interpretation_review_pending"
        assert result.errors[0].component_id == "source"
        assert result.errors[0].component_type == "source"
        assert "invented_source" in result.errors[0].message
        assert result.readiness.blockers[0].code == "interpretation_review_pending"
        assert result.readiness.blockers[0].component_id == "source"
        assert result.readiness.blockers[0].component_type == "source"
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_legacy_pending_interpretation_placeholder_returns_typed_readiness_by_default(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={"prompt_template": "Rate how {{ interpretation: cool }} this row is."},
                ),
            )
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec_set=YamlGenerator)

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert result.errors[0].error_code == "interpretation_review_pending"
        assert result.readiness.authoring_valid is True
        assert result.readiness.execution_ready is False
        assert result.readiness.completion_ready is True
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_pending_interpretation_placeholder_is_masked_for_authoring_preflight(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={"prompt_template": "Rate how {{ interpretation: cool }} this row is."},
                ),
            )
        )
        settings = _make_settings()
        captured_states: list[CompositionState] = []
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        def _generate_yaml(candidate: CompositionState) -> str:
            captured_states.append(candidate)
            return "source:\n  plugin: csv_source\n  options: {}"

        mock_yaml_gen.generate_yaml.side_effect = _generate_yaml
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                allow_pending_interpretation_placeholders=True,
            )

        assert result.is_valid is False
        assert captured_states[0].version == state.version
        assert captured_states[0].nodes[0].options["prompt_template"] == "Rate how pending interpretation this row is."
        assert state.nodes[0].options["prompt_template"] == "Rate how {{ interpretation: cool }} this row is."

    def test_approved_prompt_hash_keeps_placeholder_strict_even_in_authoring_preflight(self) -> None:
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={
                        "prompt_template": "Rate how {{ interpretation: cool }} this row is.",
                        "approved_prompt_artifact_hash": "sha256-rfc8785-v1:abc123",
                    },
                ),
            )
        )
        settings = _make_settings()
        captured_states: list[CompositionState] = []
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        def _generate_yaml(candidate: CompositionState) -> str:
            captured_states.append(candidate)
            return "source:\n  plugin: csv_source\n  options: {}"

        mock_yaml_gen.generate_yaml.side_effect = _generate_yaml
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("settings stop")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                allow_pending_interpretation_placeholders=True,
            )

        assert result.is_valid is False
        assert captured_states[0].nodes[0].options["prompt_template"] == "Rate how {{ interpretation: cool }} this row is."


class TestValidatePipelineSinkPathAllowlist:
    """Sink path allowlist — prevents arbitrary file writes via sink options."""

    def test_sink_path_outside_outputs_blocked(self) -> None:
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="evil_sink", options={"path": "/etc/cron.d/backdoor.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False
        assert any("Path traversal" in e.message for e in result.errors)
        assert any("evil_sink" in e.message for e in result.errors)

    def test_sink_path_traversal_blocked(self) -> None:
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="tricky", options={"path": "/tmp/test_data/outputs/../../etc/passwd"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False

    def test_sink_path_under_outputs_passes(self) -> None:
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="primary", options={"path": "/tmp/test_data/outputs/test-session/result.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True
        assert "All paths within allowed directories" in path_check.detail

    def test_sink_path_under_own_session_blobs_passes(self) -> None:
        """elspeth-bdc17cfdb1: a sink may target the caller's own blob subtree."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="blob_out", options={"path": "/tmp/test_data/blobs/sess-1/out.json"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id="sess-1")
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_sink_path_under_other_session_blobs_blocked(self) -> None:
        """elspeth-bdc17cfdb1: a sink targeting another session's blob subtree
        must fail the path allowlist — this is the cross-session write defect."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="blob_out", options={"path": "/tmp/test_data/blobs/sess-2/out.json"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id="sess-1")
        assert result.is_valid is False
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is False

    def test_sink_path_under_blobs_blocked_without_session(self) -> None:
        """No session identity fails closed: blob-targeted sinks are rejected,
        never allowed against the blobs root."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="blob_out", options={"path": "/tmp/test_data/blobs/sess-1/out.json"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id=None)
        assert result.is_valid is False
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is False

    def test_second_named_source_path_outside_allowed_dirs_is_blocked(self) -> None:
        """Every named source path must pass the validation allowlist."""
        state = CompositionState(
            source=None,
            sources={
                "orders": _make_source({"path": "/tmp/test_data/blobs/test-session/orders.csv"}),
                "refunds": _make_source({"path": "/etc/passwd"}),
            },
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = _FakeYamlGenerator()

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is False
        assert path_check.affected_nodes == ("source:refunds",)
        assert any("source 'refunds'" in error.message for error in result.errors)

    def test_sink_without_path_passes(self) -> None:
        """Sinks without path/file options (e.g. database) skip the check."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="db_sink", options={"connection_string": "sqlite:///out.db"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True


class TestValidatePipelineTransformProviderConfigPathAllowlist:
    """Nested transform provider_config path allowlist.

    A persist_directory under options.provider_config is a local read/write
    target and must be confined like a sink path. No shipped plugin declares
    provider_config since the Chroma retrieval transform was removed; the gate
    is option-shaped (it never reads the plugin name), so these cases put the
    option on the installed ``value_transform`` and assert the path_allowlist
    check itself, which runs before plugin option validation (settings).
    """

    def test_transform_provider_persist_directory_outside_blocked(self) -> None:
        node = _make_node(options={"provider_config": {"persist_directory": "/etc/cron.d/backdoor"}})
        state = _make_state(source_options={}, nodes=(node,))
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False
        _assert_complete_failure_ledger(result, "path_allowlist")
        assert any("Path traversal" in e.message for e in result.errors)
        assert any(e.component_type == "transform" for e in result.errors)
        assert any("persist_directory" in e.message for e in result.errors)

    def test_transform_provider_persist_directory_traversal_blocked(self) -> None:
        node = _make_node(options={"provider_config": {"persist_directory": "/tmp/test_data/outputs/../../etc/secret"}})
        state = _make_state(source_options={}, nodes=(node,))
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False
        _assert_complete_failure_ledger(result, "path_allowlist")

    def test_transform_provider_persist_directory_under_outputs_passes(self) -> None:
        node = _make_node(options={"provider_config": {"persist_directory": "/tmp/test_data/outputs/test-session/index"}})
        state = _make_state(source_options={}, nodes=(node,))
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_non_rag_transform_without_provider_config_skips_check(self) -> None:
        node = _make_node(plugin="value_transform", options={"some_field": "value"})
        state = _make_state(source_options={}, nodes=(node,))
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        # No path option anywhere → check is recorded as passed (skipped-style).
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True


def _azure_search_profile_policy_context() -> tuple[OperatorProfileRegistry, PluginAvailabilitySnapshot]:
    """The registry and the snapshot the PRODUCTION builder makes for one managed-identity search profile."""
    from elspeth.web.plugin_policy.availability import build_plugin_snapshot

    class _NoSecrets:
        def has_server_ref(self, name: str) -> bool:
            return False

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return False

        def server_generation(self, name: str) -> str | None:
            return None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    settings = WebSettings.model_validate(
        {
            **_make_settings().model_dump(),
            "plugin_allowlist": ["source:csv", "sink:csv", "transform:azure_ai_search"],
            "azure_search_profiles": [
                {
                    "alias": "policies",
                    "endpoint": "https://operator-private-marker.search.windows.net",
                    "auth": "managed_identity",
                    "indexes": ["approved-documents"],
                }
            ],
        }
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=create_catalog_service(),
        profiles=profiles,
        principal_scope="local:alice",
        secret_inventory=_NoSecrets(),
        generation_key=b"azure-search-layer-proof-key",
    )
    assert PluginId("transform", "azure_ai_search") in snapshot.available
    return profiles, snapshot


_AZURE_SEARCH_AUTHORED: dict[str, Any] = {
    "query_field": "question",
    "output_prefix": "policy",
    "schema": {"mode": "observed"},
}


@pytest.mark.parametrize("component_type", ["source", "sink"])
@pytest.mark.parametrize("managed_identity_value", [True, "yes", 1])
@pytest.mark.parametrize(
    ("rule_origin", "component_origin", "admitted"),
    [
        pytest.param(None, "https://teamstore.blob.core.windows.net", False, id="no-rule"),
        pytest.param(
            "https://teamstore.blob.core.windows.net",
            "https://other.blob.core.windows.net",
            False,
            id="other-address",
        ),
        pytest.param(
            "https://teamstore.blob.core.windows.net",
            "https://teamstore.blob.core.windows.net",
            True,
            id="admitted",
        ),
        pytest.param(
            "https://teamstore.blob.core.windows.net:8443",
            "https://TEAMSTORE.BLOB.CORE.WINDOWS.NET:8443/",
            True,
            id="normalized-origin",
        ),
    ],
)
def test_web_validation_applies_blob_managed_identity_origin_policy(
    tmp_path: Path,
    component_type: str,
    managed_identity_value: object,
    rule_origin: str | None,
    component_origin: str,
    admitted: bool,
) -> None:
    settings, snapshot, profiles = _blob_identity_web_context(tmp_path, component_type)
    input_path = tmp_path / "blobs" / "managed-identity-origin" / "input.csv"
    input_path.parent.mkdir(parents=True)
    input_path.write_text("name\nAda\n", encoding="utf-8")
    (tmp_path / "outputs").mkdir()
    identity_options = {
        "auth_mode": "managed_identity",
        "use_managed_identity": managed_identity_value,
        "account_url": component_origin,
        "container": "data",
        "blob_path": "rows.csv",
        "format": "csv",
        "schema": {"mode": "observed"},
    }
    if component_type == "source":
        state = CompositionState(
            source=SourceSpec(
                plugin="azure_blob",
                on_success="rows",
                options=identity_options,
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="rows",
                    plugin="csv",
                    options={"path": "outputs/out.csv", "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )
    else:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": "blobs/managed-identity-origin/input.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="rows", plugin="azure_blob", options=identity_options, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
    policy = SecretWiringPolicy(
        rules=() if rule_origin is None else (SecretWiringRule(None, component_type, "azure_blob", "use_managed_identity", rule_origin),)
    )

    result = validation_module.validate_pipeline(
        state,
        settings,
        yaml_generator_module,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        secret_wiring_policy=policy,
        session_id="managed-identity-origin",
    )

    assert result.is_valid is admitted
    if not admitted:
        rendered = " ".join(error.message for error in result.errors)
        assert "option 'use_managed_identity'" in rendered
        assert "secret_wiring_allowlist" in rendered
        if rule_origin is not None:
            assert rule_origin not in rendered


def test_web_validation_reads_false_managed_identity_flag_as_sas(tmp_path: Path) -> None:
    settings, snapshot, profiles = _blob_identity_web_context(tmp_path, "source")
    (tmp_path / "outputs").mkdir()
    state = CompositionState(
        source=SourceSpec(
            plugin="azure_blob",
            on_success="rows",
            options={
                "use_managed_identity": "false",
                "sas_token": {"secret_ref": "BLOB_KEY"},
                "account_url": "https://teamstore.blob.core.windows.net",
                "container": "data",
                "blob_path": "rows.csv",
                "format": "csv",
                "schema": {"mode": "observed"},
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="rows",
                plugin="csv",
                options={"path": "outputs/out.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )

    result = validation_module.validate_pipeline(
        state,
        settings,
        yaml_generator_module,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        secret_service=FakeSecretService({"BLOB_KEY"}),
        secret_wiring_policy=SecretWiringPolicy(
            rules=(SecretWiringRule("BLOB_KEY", "source", "azure_blob", "sas_token", "https://teamstore.blob.core.windows.net"),)
        ),
        user_id="alice",
        session_id="managed-identity-origin",
    )

    assert result.is_valid is True


class TestValidatePipelineAzureAISearchIsProfileOnly:
    """The guarantee that replaces the managed-identity refusal, at the validation layer.

    A web author reaches Azure AI Search only through an operator profile: no raw
    endpoint, no raw managed identity, and nothing private beside a profile.
    """

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param(
                {"endpoint": "https://tenant-b.search.windows.net", "index": "payroll", "use_managed_identity": True},
                id="raw-managed-identity-no-profile",
            ),
            pytest.param(
                {"endpoint": "https://tenant-b.search.windows.net", "index": "payroll", "api_key": "k"},
                id="raw-api-key-no-profile",
            ),
            pytest.param(
                {"profile": "policies", "index": "approved-documents", "endpoint": "https://evil.example.com"}, id="profile-plus-endpoint"
            ),
            pytest.param(
                {"profile": "policies", "index": "approved-documents", "use_managed_identity": True}, id="profile-plus-managed-identity"
            ),
            pytest.param({"profile": "policies", "index": "approved-documents", "client_id": "abc"}, id="profile-plus-client-id"),
            pytest.param({"profile": "policies", "index": "approved-documents", "api_key": "k"}, id="profile-plus-api-key"),
            pytest.param(
                {"profile": "policies", "index": "approved-documents", "api_version": "2020-06-30"}, id="profile-plus-api-version"
            ),
            pytest.param({"profile": "policies", "index": "hr-records"}, id="index-outside-the-pin"),
            pytest.param({"profile": "someone-elses", "index": "approved-documents"}, id="unknown-profile"),
        ],
    )
    def test_refused_before_anything_is_materialized(self, options: dict[str, Any]) -> None:
        profiles, snapshot = _azure_search_profile_policy_context()
        state = _make_state(
            nodes=(_make_node(plugin="azure_ai_search", options={**_AZURE_SEARCH_AUTHORED, **options}),),
            outputs=(_make_output(),),
        )
        yaml_generator = MagicMock(spec=YamlGenerator)

        result = validation_module.validate_pipeline(
            state,
            _make_settings(),
            yaml_generator,
            plugin_snapshot=snapshot,
            profile_registry=profiles,
            catalog=create_catalog_service(),
            session_id="test-session",
        )

        assert result.is_valid is False
        assert _check(result, "operator_profile_options").passed is False
        yaml_generator.generate_yaml.assert_not_called()
        rendered = " ".join(error.message for error in result.errors)
        for private_value in ("tenant-b", "evil.example.com", "operator-private-marker"):
            assert private_value not in rendered

    def test_a_profiled_node_passes_the_profile_check(self) -> None:
        """Control: the refusals above are about the options, not the plugin being unreachable."""
        profiles, snapshot = _azure_search_profile_policy_context()
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="azure_ai_search", options={**_AZURE_SEARCH_AUTHORED, "profile": "policies", "index": "approved-documents"}
                ),
            ),
            outputs=(_make_output(),),
        )

        result = validate_plugin_policy(state, snapshot=snapshot, profile_registry=profiles, catalog=create_catalog_service())

        assert result.findings == ()
        assert result.executable_state.nodes[0].options["use_managed_identity"] is True


class TestValidatePipelineLlmRetryBudgetPolicy:
    """Valid multi-query options reach the shared settings loader."""

    @staticmethod
    def _llm_multi_query_options(**overrides: Any) -> dict[str, Any]:
        options: dict[str, Any] = {
            "provider": "openrouter",
            "model": "openai/gpt-4o-mini",
            "api_key": "test-key",
            "prompt_template": "Classify {{ text }}.",
            "schema": {"mode": "observed"},
            "required_input_fields": [],
            "queries": [
                {
                    "name": "classify",
                    "input_fields": {"text": "body"},
                }
            ],
        }
        options.update(overrides)
        return options

    @pytest.mark.parametrize(
        "overrides",
        [{}, {"max_capacity_retry_seconds": "30.0"}, {"max_capacity_retry_seconds": 3600}, {"pool_size": "2.0"}],
    )
    def test_multi_query_llm_reaches_settings_validation(self, overrides: dict[str, object]) -> None:
        node = _make_node(plugin="llm", options=self._llm_multi_query_options(**overrides))
        state = _make_state(source_options={}, nodes=(node,))
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, allow_pending_interpretation_placeholders=True)

        mock_load.assert_called_once()
        assert _check(result, "llm_base_url_policy").passed is True
        assert _check(result, "settings_load").passed is False


class TestValidatePipelineSemanticContractsLegacy:
    """Validation must catch transform pairings that violate line framing.

    Renamed from TestValidatePipelineTransformFraming when the
    transform_framing check was replaced with the generic
    semantic_contracts check (Phase 4 Task 4.3). The web_scrape ->
    line_explode regression surface remains the same; only the check
    name in the response changes.
    """

    @staticmethod
    def _make_web_scrape_line_explode_state(
        *,
        scrape_options: dict[str, Any] | None = None,
    ) -> CompositionState:
        web_scrape_options = {
            "schema": {"mode": "flexible", "fields": ["url: str"]},
            "required_input_fields": ["url"],
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "content_fingerprint",
            "format": "text",
            "fingerprint_mode": "content",
            "http": {
                "abuse_contact": "pipeline@example.com",
                "scraping_reason": "test scrape",
                "allowed_hosts": "public_only",
            },
        }
        web_scrape_options.update(scrape_options or {})
        return CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="scrape_in",
                options={
                    "path": "/tmp/test_data/blobs/test-session/urls.txt",
                    "column": "url",
                    "schema": {"mode": "fixed", "fields": ["url: str"]},
                },
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="scrape_page",
                    node_type="transform",
                    plugin="web_scrape",
                    input="scrape_in",
                    on_success="explode_in",
                    on_error="discard",
                    options=web_scrape_options,
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
                NodeSpec(
                    id="split_lines",
                    node_type="transform",
                    plugin="line_explode",
                    input="explode_in",
                    on_success="results",
                    on_error="discard",
                    options={
                        "schema": {
                            "mode": "flexible",
                            "fields": [
                                "url: str",
                                "content: str",
                                "content_fingerprint: str",
                            ],
                        },
                        "required_input_fields": ["content"],
                        "source_field": "content",
                        "output_field": "line",
                        "include_index": True,
                        "index_field": "line_index",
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
                    name="results",
                    plugin="json",
                    options={"path": "/tmp/test_data/outputs/test-session/lines.json", "format": "json"},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

    def test_compact_web_scrape_text_fails_before_yaml_generation(self) -> None:
        state = self._make_web_scrape_line_explode_state()
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "semantic_contracts").passed is False
        # The semantic validator's diagnostic names the requirement code
        # and the observed framing; the legacy framing validator named
        # "text_separator". Both validators run in Phase 4-5; whichever
        # produced an error first short-circuits, so we accept either
        # surface form. Phase 6 deletes the legacy validator.
        assert any(
            "text_separator" in error.message or "line_framed_text" in error.message or "text_framing" in error.message
            for error in result.errors
        )
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_newline_framed_web_scrape_text_reaches_yaml_generation(self) -> None:
        state = self._make_web_scrape_line_explode_state(
            scrape_options={"text_separator": "\n"},
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert _check(result, "semantic_contracts").passed is True
        mock_yaml_gen.generate_yaml.assert_called_once_with(state)


class TestValidatePipelineSemanticContracts:
    """The /validate route must surface the semantic_contracts check.

    Uses a wardline-shape state (web_scrape -> line_explode -> sink) but
    with paths that pass the path_allowlist, so semantic_contracts is
    actually exercised. The Phase 3 _wardline_state fixture is composer-
    test-shaped (paths like ``data/url.csv``) and would short-circuit at
    path_allowlist when fed through validate_pipeline_for_trained_operator.
    """

    @staticmethod
    def _make_state(text_separator: str = " ") -> CompositionState:
        return CompositionState(
            metadata=PipelineMetadata(name="wardline"),
            version=1,
            edges=(),
            source=SourceSpec(
                plugin="csv",
                on_success="scrape_in",
                options={
                    "path": "/tmp/test_data/blobs/test-session/url.csv",
                    "schema": {"mode": "fixed", "fields": ["url: str"]},
                },
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="scrape",
                    node_type="transform",
                    plugin="web_scrape",
                    input="scrape_in",
                    on_success="explode_in",
                    on_error="errors",
                    options={
                        "schema": {"mode": "flexible", "fields": ["url: str"]},
                        "required_input_fields": ["url"],
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "fingerprint",
                        "format": "text",
                        "text_separator": text_separator,
                        "http": {
                            "abuse_contact": "x@example.com",
                            "scraping_reason": "t",
                            "timeout": 5,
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
                    id="explode",
                    node_type="transform",
                    plugin="line_explode",
                    input="explode_in",
                    on_success="sink",
                    on_error="errors",
                    options={
                        "schema": {"mode": "flexible", "fields": ["content: str"]},
                        "source_field": "content",
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            outputs=(
                OutputSpec(
                    name="sink",
                    plugin="json",
                    options={"path": "/tmp/test_data/outputs/test-session/out.json"},
                    on_write_failure="discard",
                ),
                OutputSpec(
                    name="errors",
                    plugin="json",
                    options={"path": "/tmp/test_data/outputs/test-session/err.json"},
                    on_write_failure="discard",
                ),
            ),
        )

    def test_compact_text_fails_with_semantic_contracts_check_name(self) -> None:
        state = self._make_state(text_separator=" ")
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "semantic_contracts").passed is False

    def test_newline_text_passes_semantic_contracts_check(self) -> None:
        state = self._make_state(text_separator="\n")
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        # Subsequent checks may still fail (depends on fixture); we only
        # assert semantic_contracts itself passed.
        assert _check(result, "semantic_contracts").passed is True

    def test_single_query_llm_string_rejected_before_json_explode_runtime(self) -> None:
        """A single-query LLM response_field is str, not a json_explode array."""
        state = CompositionState(
            metadata=PipelineMetadata(name="llm-json-explode-contract"),
            version=1,
            edges=(),
            source=SourceSpec(
                plugin="csv",
                on_success="llm_in",
                options={
                    "path": "/tmp/test_data/blobs/test-session/prompts.csv",
                    "schema": {"mode": "fixed", "fields": ["topic: str"]},
                },
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="ask_llm",
                    node_type="transform",
                    plugin="llm",
                    input="llm_in",
                    on_success="explode_in",
                    on_error="discard",
                    options={
                        "provider": "openrouter",
                        "api_key": "test-key",
                        "model": "openai/gpt-4o",
                        "prompt_template": "Return three themes.",
                        "response_field": "llm_response",
                        "schema": {"mode": "observed"},
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
                NodeSpec(
                    id="explode_themes",
                    node_type="transform",
                    plugin="json_explode",
                    input="explode_in",
                    on_success="results",
                    on_error="discard",
                    options={
                        "schema": {
                            "mode": "flexible",
                            "fields": ["llm_response: str"],
                        },
                        "array_field": "llm_response",
                        "output_field": "theme",
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            outputs=(
                OutputSpec(
                    name="results",
                    plugin="json",
                    options={"path": "/tmp/test_data/outputs/test-session/themes.json"},
                    on_write_failure="discard",
                ),
            ),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "semantic_contracts").passed is False
        assert any(
            error.component_id == "explode_themes"
            and "json_explode.array_field.list" in error.message
            and "value_type=str" in error.message
            and (
                "json_explode requires list field; LLM response_field is str. "
                "Use structured-output parsing or a transform that parses JSON object/string first."
            )
            in error.message
            for error in result.errors
        )
        mock_yaml_gen.generate_yaml.assert_not_called()


class TestValidatePipelineRelativePaths:
    """Relative paths must resolve against data_dir, not CWD."""

    def test_relative_sink_path_resolves_against_data_dir(self) -> None:
        """outputs/result.csv should resolve under {data_dir}/outputs/."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="primary", options={"path": "outputs/result.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_relative_source_path_resolves_against_data_dir(self) -> None:
        """blobs/data.csv should resolve under {data_dir}/blobs/."""
        state = _make_state(
            source_options={"path": "blobs/test-session/data.csv"},
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_relative_traversal_still_blocked(self) -> None:
        """../etc/passwd relative to data_dir must still be blocked."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="evil", options={"path": "../etc/passwd"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)
        assert result.is_valid is False
        assert any("Path traversal" in e.message for e in result.errors)

    def test_relative_sink_path_under_own_session_blobs(self) -> None:
        """blobs/<session>/out.json resolves under the caller's own subtree
        (elspeth-bdc17cfdb1); the session segment is load-bearing."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="blob_out", options={"path": "blobs/sess-1/out.json"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id="sess-1")
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is True

    def test_relative_sink_path_at_blobs_root_blocked(self) -> None:
        """blobs/out.json (no session segment) resolves to the shared blobs
        root, which no session may write — the pre-fix contract this class
        used to pin."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(name="blob_out", options={"path": "blobs/out.json"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen, session_id="sess-1")
        assert result.is_valid is False
        path_check = next(c for c in result.checks if c.name == "path_allowlist")
        assert path_check.passed is False


class TestValidatePipelineSuccess:
    @patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_valid_pipeline_returns_all_checks_passed(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
        mock_assemble: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_settings = _fake_settings()
        mock_load.return_value = mock_settings

        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        mock_graph = _runtime_graph_mock()
        mock_build_graph.return_value = mock_graph
        mock_assemble.return_value = _fake_pipeline_config()

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is True
        assert len(result.checks) == 22
        assert all(c.passed for c in result.checks)
        assert [check.name for check in result.checks[:11]] == [
            "plugin_enablement",
            "operator_profile_options",
            "required_control_availability",
            "required_control_coverage",
            "path_allowlist",
            "web_scrape_network_policy",
            "web_fetch_resource_policy",
            "secret_refs",
            "semantic_contracts",
            "batch_transform_options",
            "interpretation_review",
        ]
        # B11 fix: path_allowlist check is always recorded
        assert _check(result, "path_allowlist").passed is True
        assert _check(result, "web_scrape_network_policy").passed is True
        assert _check(result, "llm_base_url_policy").passed is True
        assert _check(result, "llm_tracing_policy").passed is True
        assert _check(result, "aws_s3_endpoint_url_policy").passed is True
        assert _check(result, "aws_s3_source_policy").passed is True
        assert _check(result, "web_fetch_resource_policy").passed is True
        assert _check(result, "secret_refs").passed is True
        assert _check(result, "blob_inline_refs").passed is True
        assert _check(result, "semantic_contracts").passed is True
        assert _check(result, "batch_transform_options").passed is True
        assert _check(result, "value_source_compliance").passed is True
        assert _check(result, "route_target_resolution").passed is True
        assert _check(result, "interpretation_review").passed is True
        assert result.readiness.authoring_valid is True
        assert result.readiness.execution_ready is True
        assert result.readiness.completion_ready is True
        assert result.errors == []
        assert result.warnings == []

        # Verify real engine functions were called
        mock_load.assert_called_once()
        mock_instantiate.assert_called_once()
        assert mock_instantiate.call_args.args == (mock_settings,)
        assert isinstance(mock_instantiate.call_args.kwargs["plugin_snapshot"], PluginAvailabilitySnapshot)
        mock_build_graph.assert_called_once()
        mock_graph.validate.assert_called_once()
        mock_assemble.assert_called_once()
        assert mock_assemble.call_args.kwargs["sources"] == mock_bundle.sources
        mock_graph.validate_edge_compatibility.assert_called_once()

    @patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_validate_pipeline_surfaces_graph_warnings(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
        mock_assemble: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_settings = _fake_settings()
        mock_load.return_value = mock_settings

        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        mock_graph = _runtime_graph_mock(
            validation_warnings=(
                GraphValidationWarning(
                    code="DIVERT_COALESCE_REQUIRE_ALL",
                    message="Transform 't_a' has on_error routing and feeds require_all coalesce 'join'.",
                    node_ids=("t_a", "join"),
                ),
            )
        )
        mock_build_graph.return_value = mock_graph
        mock_assemble.return_value = _fake_pipeline_config()

        state = _make_state()
        settings = _make_settings()

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is True
        assert len(result.warnings) == 1
        assert result.warnings[0].component_id == "t_a"
        assert result.warnings[0].component_type == "graph"
        assert result.warnings[0].warning_code == "DIVERT_COALESCE_REQUIRE_ALL"
        assert "require_all coalesce" in result.warnings[0].message
        graph_check = _check(result, "graph_structure")
        assert graph_check.passed is True
        assert graph_check.affected_nodes == ("t_a",)


class TestValidatePipelineExportNoResolverSecretRef:
    """Export-YAML preflight runs ``validate_pipeline_for_trained_operator`` with ``secret_service=None``.

    A credential field wired as a ``{secret_ref: NAME}`` marker must not cause a
    plugin-instantiation false-failure in the no-resolver path. Regression guard
    for the bug where the YAML-export button reported "Current composition state
    failed runtime preflight" for a pipeline that *ran successfully*: run
    preflight resolves the secret, but export preflight (no resolver, by design,
    so resolved secret values can never reach error prose) tried to instantiate
    the LLM plugin from an unresolved ``{secret_ref}`` dict and hit
    ``api_key: Input should be a valid string``.
    """

    def _secret_ref_llm_state(self, tmp_path: Path) -> CompositionState:
        from elspeth.contracts.hashing import stable_hash

        # Source paths must resolve under data_dir/blobs, sink paths under
        # data_dir/outputs (allowed_source_directories / allowed_sink_directories).
        blobs_dir = tmp_path / "blobs" / "test-session"
        blobs_dir.mkdir(parents=True)
        text_path = blobs_dir / "input.txt"
        text_path.write_text("hello world\n", encoding="utf-8")
        prompt_template = "Summarise: {{ row.text }}"
        model = "openai/gpt-4o-mini"
        # An LLM node with a prompt_template and a model carries resolved
        # prompt-template and model-choice review requirements once the
        # composer has surfaced them — mirror that so interpretation_review
        # passes and validation reaches the plugin-instantiation step (where the
        # secret-marker bug lives).
        interpretation_requirements = [
            {
                "id": "prompt_template_review:llm",
                "kind": "llm_prompt_template",
                "user_term": "llm_prompt_template:llm",
                "status": "resolved",
                "draft": prompt_template,
                "event_id": "evt-prompt",
                "accepted_value": prompt_template,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": stable_hash(prompt_template),
            },
            {
                "id": "model_choice_review:llm",
                "kind": "llm_model_choice",
                "user_term": "llm_model_choice:llm",
                "status": "resolved",
                "draft": model,
                "event_id": "evt-model",
                "accepted_value": model,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": stable_hash(model),
            },
        ]
        return CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="llm_in",
                options={"path": str(text_path), "column": "text", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="llm",
                    node_type="transform",
                    plugin="llm",
                    input="llm_in",
                    on_success="main",
                    on_error="discard",
                    options={
                        "provider": "openrouter",
                        "model": model,
                        "prompt_template": prompt_template,
                        "response_field": "summary",
                        "required_input_fields": ["text"],
                        # The credential is wired as a secret_ref marker, exactly
                        # as the composer persists an LLM api_key.
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                        "schema": {"mode": "observed", "guaranteed_fields": ["summary"]},
                        INTERPRETATION_REQUIREMENTS_KEY: interpretation_requirements,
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
                    name="main",
                    plugin="json",
                    options={"path": "outputs/out.json", "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

    def test_unresolved_secret_ref_does_not_block_export_preflight(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from elspeth.web.composer import yaml_generator as composer_yaml_generator

        state = self._secret_ref_llm_state(tmp_path)
        result = validate_pipeline_for_trained_operator(
            state,
            SimpleNamespace(data_dir=tmp_path),
            composer_yaml_generator,
            secret_service=None,
            user_id=None,
        )

        api_key_errors = [e for e in result.errors if "api_key" in (e.message or "")]
        assert not api_key_errors, f"export preflight false-failed on a wired secret_ref marker: {[e.message for e in api_key_errors]}"
        checks = {c.name: c for c in result.checks}
        assert checks["plugin_instantiation"].passed is True, checks["plugin_instantiation"].detail

    def test_export_yaml_still_serializes_the_secret_ref_marker(self, tmp_path: Path) -> None:
        """Leak invariant: the placeholder substituted for preflight must never
        reach the exported YAML, which is generated separately from the original
        state and must keep the real ``{secret_ref}`` marker.
        """
        from elspeth.core.secrets import SECRET_REF_VALIDATION_PLACEHOLDER
        from elspeth.web.composer.yaml_generator import generate_public_yaml

        state = self._secret_ref_llm_state(tmp_path)
        public_yaml = generate_public_yaml(state)
        assert "secret_ref: OPENROUTER_API_KEY" in public_yaml
        assert SECRET_REF_VALIDATION_PLACEHOLDER not in public_yaml


class TestValidatePipelineSettingsFailure:
    def test_file_backed_template_options_fail_during_web_settings_load_before_plugins(self) -> None:
        pipeline_yaml = """
sources:
  source:
    plugin: csv
    on_success: transform_in
    options: {}
transforms:
  - name: classify
    plugin: llm
    input: transform_in
    on_success: results
    on_error: results
    options:
      template_file: prompt.txt
      lookup_file: lookup.yaml
      system_prompt_file: system.txt
sinks:
  primary:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
"""
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = pipeline_yaml
        state = _make_state(nodes=(_make_node(plugin="llm"),), outputs=(_make_output(),))
        settings = _make_settings()

        with patch("elspeth.web.execution.validation.instantiate_runtime_plugins") as mock_instantiate:
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "settings_load").passed is False
        assert any("template_file" in error.message and "load_settings()" in error.message for error in result.errors)
        mock_instantiate.assert_not_called()

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    def test_pydantic_validation_error_short_circuits(
        self,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "bad: yaml"
        # Note: from_exception_data() is a Pydantic v2 internal API. If this breaks
        # on a Pydantic upgrade, replace with: `ElspethSettings(bad_field="x")` to
        # trigger a real PydanticValidationError.
        mock_load.side_effect = PydanticValidationError.from_exception_data(
            title="ElspethSettings",
            line_errors=[
                {
                    "type": "missing",
                    "loc": ("source",),
                    "input": {},
                }
            ],
        )

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "path_allowlist").passed is True
        assert _check(result, "secret_refs").passed is True
        assert _check(result, "settings_load").passed is False
        # Downstream checks are skipped but recorded
        skipped = [c for c in result.checks if "Skipped" in c.detail]
        assert len(skipped) >= 1
        assert all(not c.passed for c in skipped)
        assert len(result.errors) >= 1

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    def test_file_not_found_error_from_settings(
        self,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv\n  options: {}"
        mock_load.side_effect = ValueError("invalid settings")

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "settings_load").passed is False


class TestValidatePipelinePluginFailure:
    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    def test_unknown_plugin_returns_attributed_error(
        self,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: unknown\n  options: {}"
        mock_load.return_value = _fake_settings()
        from elspeth.plugins.infrastructure.manager import PluginNotFoundError

        mock_instantiate.side_effect = PluginNotFoundError("Unknown source plugin: 'unknown'")

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "settings_load").passed is True
        assert _check(result, "plugin_instantiation").passed is False
        assert any("unknown" in e.message.lower() for e in result.errors)

    def test_real_text_source_config_error_returns_validation_result(self) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: text
    on_success: transform_in
    options:
      on_validation_failure: discard
transforms:
- name: append_world
  plugin: value_transform
  input: transform_in
  on_success: results
  on_error: results
  options:
    schema:
      mode: fixed
      fields:
      - 'line: str'
      - 'result: str'
    operations:
    - target: result
      expression: row['line'] + ' world'
sinks:
  results:
    plugin: csv
    on_write_failure: discard
    options:
      schema:
        mode: fixed
        fields:
        - 'line: str'
        - 'result: str'
      path: outputs/hello_world.csv
      mode: write
"""

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "settings_load").passed is True
        assert _check(result, "plugin_instantiation").passed is False
        assert any("source 'text'" in e.message.lower() for e in result.errors)
        assert all("textsourceconfig" not in e.message.lower() for e in result.errors)
        assert all("pydantic.dev" not in e.message.lower() for e in result.errors)
        assert any("path" in e.message.lower() for e in result.errors)
        assert any("schema" in e.message.lower() for e in result.errors)
        assert any("column" in e.message.lower() for e in result.errors)


class TestValidatePipelineGraphFailure:
    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_graph_validation_error_attributed_to_node(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_load.return_value = _fake_settings()
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        mock_graph = _runtime_graph_mock(validate_side_effect=GraphValidationError("Route destination 'nonexistent' in gate_1 not found"))
        mock_build_graph.return_value = mock_graph

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "graph_structure").passed is False
        assert len(result.errors) >= 1

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_edge_compatibility_error(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_load.return_value = _fake_settings()
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        mock_graph = _runtime_graph_mock(
            edge_validation_side_effect=GraphValidationError("Schema mismatch on edge transform_1 -> sink_primary")
        )
        mock_build_graph.return_value = mock_graph

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "graph_structure").passed is True
        assert _check(result, "schema_compatibility").passed is False


class TestValidatePipelineNoBareCatch:
    """W18 fix: unexpected exceptions propagate — no bare except Exception."""

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    def test_unexpected_exception_propagates(
        self,
        mock_load: MagicMock,
    ) -> None:
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_load.side_effect = RuntimeError("Unexpected engine bug")

        state = _make_state()
        settings = _make_settings()
        # RuntimeError is NOT in the typed exception list — it must propagate
        with pytest.raises(RuntimeError, match="Unexpected engine bug"):
            validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)


class TestValidatePipelineInMemoryLoading:
    """Verify settings loading uses in-memory loader, matching execution service."""

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_settings_loaded_from_yaml_string(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        """Settings load in memory from the bounded-loaded mapping, not file-based."""
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_settings = _fake_settings()
        mock_load.return_value = mock_settings
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle
        mock_graph = _runtime_graph_mock()
        mock_build_graph.return_value = mock_graph

        state = _make_state()
        settings = _make_settings()
        validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        # In-memory loader called with the mapping parsed from the YAML content
        mock_load.assert_called_once()
        loaded_config = mock_load.call_args.args[0]
        assert type(loaded_config) is dict
        assert loaded_config["source"]["plugin"] == "csv_source"


# ── Secret Ref Helpers ────────────────────────────────────────────────


class FakeSecretService(ScopedSecretResolver):
    """Minimal WebSecretResolver stand-in for validation tests."""

    _VALID_FINGERPRINT = "a" * 64

    def __init__(self, available_refs: set[str], inventory_refs: set[str] | None = None) -> None:
        self._available = available_refs
        self._inventory = available_refs | (inventory_refs or set())

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [
            SecretInventoryItem(
                name=name,
                scope="user",
                available=name in self._available,
                reason=None if name in self._available else "value_decryption_failed",
            )
            for name in sorted(self._inventory)
        ]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self._available

    def has_ref_scoped(self, user_id: str, name: str, scope: SecretScope) -> bool:
        return scope != "org" and name in self._available

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return scope != "org" and name in self._inventory

    def access_recorder(
        self,
        occurrence_kind: SecretResolutionOccurrenceKind,
        run_id: str | None = None,
    ) -> AbstractContextManager[SecretAccessRecorder]:
        return recorded_scoped_secret_accesses(occurrence_kind, run_id)

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        if name in self._available:
            return ResolvedSecret(name=name, value="fake", scope="user", fingerprint=self._VALID_FINGERPRINT)
        return None

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        return self.resolve(user_id, name) if scope == "user" else None


class TestCollectSecretRefs:
    """Unit tests for _collect_secret_refs helper."""

    def test_empty_dict(self) -> None:
        assert _collect_secret_refs({}) == []

    def test_single_secret_ref(self) -> None:
        assert _collect_secret_refs({"secret_ref": "API_KEY"}) == [("API_KEY", None)]

    def test_scoped_secret_ref(self) -> None:
        assert _collect_secret_refs({"secret_ref": "API_KEY", "secret_scope": "server"}) == [("API_KEY", "server")]

    def test_nested_secret_ref(self) -> None:
        data = {"sources": {"primary": {"options": {"api_key": {"secret_ref": "MY_KEY"}}}}}
        assert _collect_secret_refs(data) == [("MY_KEY", None)]

    def test_multiple_refs(self) -> None:
        data = {
            "auth": {"secret_ref": "TOKEN"},
            "db": {"password": {"secret_ref": "DB_PASS"}},
        }
        refs = _collect_secret_refs(data)
        assert sorted(refs) == [("DB_PASS", None), ("TOKEN", None)]

    def test_list_with_refs(self) -> None:
        data = [{"secret_ref": "A"}, {"secret_ref": "B"}]
        assert _collect_secret_refs(data) == [("A", None), ("B", None)]

    def test_non_secret_dict(self) -> None:
        data = {"secret_ref": "KEY", "extra": "field"}  # len > 1, not a secret ref
        assert _collect_secret_refs(data) == []

    def test_mapping_proxy_type(self) -> None:
        """Frozen dataclass fields use MappingProxyType — must be walkable."""
        from types import MappingProxyType

        data = MappingProxyType({"api_key": MappingProxyType({"secret_ref": "KEY"})})
        assert _collect_secret_refs(data) == [("KEY", None)]


class TestValidatePipelineSecretRefs:
    """Secret ref validation check in validate_pipeline_for_trained_operator()."""

    def test_org_scope_is_reported_as_unresolved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.secrets.server_store import ServerSecretStore
        from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
        from elspeth.web.secrets.user_store import UserSecretStore
        from elspeth.web.sessions.engine import create_session_engine
        from elspeth.web.sessions.schema import initialize_session_schema
        from tests.fixtures.identities import ensure_test_identity

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-validation-fingerprint-key")
        engine = create_session_engine("sqlite:///:memory:")
        initialize_session_schema(engine)
        with engine.begin() as connection:
            ensure_test_identity(connection, identity_id="user-1")
        service = WebSecretService(
            user_store=UserSecretStore(engine=engine, master_key="test-validation-master-key"),
            server_store=ServerSecretStore(allowlist=()),
        )
        resolver = ScopedSecretResolver(
            service,
            "local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )
        state = _make_state(
            source_options={"api_key": {"secret_ref": "ORG_KEY", "secret_scope": "org"}},
        )

        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            MagicMock(spec=YamlGenerator),
            secret_service=resolver,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").outcome_code == "secret_refs.unresolved"

    def test_missing_refs_fail_validation(self) -> None:
        """Validation fails when secret refs can't be resolved."""
        state = _make_state(
            source_options={"api_key": {"secret_ref": "MISSING_KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is False
        assert secret_check.outcome_code == "secret_refs.unresolved"
        assert "MISSING_KEY" in secret_check.detail
        assert any("MISSING_KEY" in e.message for e in result.errors)
        # Downstream checks should be skipped
        assert any("Skipped" in c.detail for c in result.checks if c.name == "settings_load")
        assert _check(result, "settings_load").outcome_code == "validation.skipped_after_failure"

    def test_second_named_source_missing_ref_fails_validation(self) -> None:
        state = CompositionState(
            source=None,
            sources={
                "orders": _make_source({"api_key": {"secret_ref": "ORDERS_KEY"}}),
                "refunds": _make_source({"api_key": {"secret_ref": "MISSING_REFUNDS_KEY"}}),
            },
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings()
        mock_yaml_gen = _FakeYamlGenerator()
        secret_svc = FakeSecretService(available_refs={"ORDERS_KEY"})

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        assert "MISSING_REFUNDS_KEY" in _check(result, "secret_refs").detail
        assert any("MISSING_REFUNDS_KEY" in error.message for error in result.errors)

    def test_all_refs_present_passes(self) -> None:
        """Validation passes when all secret refs are resolvable."""
        state = _make_state(
            source_options={"api_key": {"secret_ref": "MY_KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs={"MY_KEY"})

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
                secret_wiring_policy=_wiring_rules(("MY_KEY", "source", "csv", "api_key")),
            )

        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is True
        assert secret_check.outcome_code == "secret_refs.resolved"
        assert "1 secret reference(s) resolved" in secret_check.detail

    def test_no_secret_refs_emits_structured_no_refs_outcome(self) -> None:
        """A composition with no secret markers records that fact structurally."""
        state = _make_state(source_options={})
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set())

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
            )

        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is True
        assert secret_check.outcome_code == "secret_refs.no_refs"

    def test_no_secret_service_skips_check(self) -> None:
        """Without secret_service, the check is skipped (passed=True)."""
        state = _make_state(
            source_options={"api_key": {"secret_ref": "KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is True
        assert secret_check.outcome_code == "secret_refs.skipped_no_service"
        assert "skipped" in secret_check.detail.lower()

    def test_refs_in_node_options_detected(self) -> None:
        """Secret refs in node options are found and validated."""
        state = _make_state(
            source_options={},
            nodes=(_make_node(options={"token": {"secret_ref": "NODE_TOKEN"}}),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert any("NODE_TOKEN" in e.message for e in result.errors)

    def test_refs_in_output_options_detected(self) -> None:
        """Secret refs in output options are found and validated."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(options={"password": {"secret_ref": "DB_PASS"}}),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert any("DB_PASS" in e.message for e in result.errors)

    def test_multiple_missing_refs_listed(self) -> None:
        """All missing refs are collected and reported at once."""
        state = _make_state(
            source_options={
                "api_key": {"secret_ref": "REF_A"},
                "token": {"secret_ref": "REF_B"},
            },
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs={"REF_A"})  # REF_B missing

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
            secret_wiring_policy=_wiring_rules(
                ("REF_A", "source", "csv", "api_key"),
                ("REF_B", "source", "csv", "token"),
            ),
        )

        assert result.is_valid is False
        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert "REF_B" in secret_check.detail
        assert "REF_A" not in secret_check.detail  # REF_A resolved fine

    def test_raw_env_marker_for_inventory_secret_uses_secret_ref_preflight(self) -> None:
        """Known web secret names must not bypass preflight via ${VAR} syntax."""
        state = _make_state(
            source_options={"api_key": "${OPENROUTER_API_KEY}"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(
            available_refs=set(),
            inventory_refs={"OPENROUTER_API_KEY"},
        )

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is False
        assert "OPENROUTER_API_KEY" in secret_check.detail
        assert any("OPENROUTER_API_KEY" in e.message for e in result.errors)


class TestValidatePipelineFabricatedCredentials:
    """Issue elspeth-72d1dccd44 / S1A regression: literal placeholder strings in
    credential-bearing fields must be rejected by the secret_refs check.

    The runtime treats fields like ``api_key`` / ``password`` / ``*_token`` as
    credential-bearing (see ``elspeth.core.secrets.is_secret_field``). The
    composer's ``secret_refs`` validator must enforce the same contract: such
    fields hold a wired ``{secret_ref: ...}`` marker, an inventory env-marker,
    or are absent — never a literal placeholder string.

    Source: docs/composer/evidence/composer-llm-eval-2026-05-01.md S1A architectural finding #3.
    """

    _PLACEHOLDER = "WILL_BE_WIRED_FROM_OPENROUTER_API_KEY"
    _TEXTRACT_ACCESS_ID = "TEXTRACT_LITERAL_ACCESS_ID"  # secret-scan: allow-this-line
    _TEXTRACT_SECRET_KEY = "TEXTRACT_LITERAL_SECRET_KEY"  # secret-scan: allow-this-line
    _TEXTRACT_SESSION_TOKEN = "TEXTRACT_LITERAL_SESSION_TOKEN"  # secret-scan: allow-this-line

    def _assert_value_redacted(self, result, *, value: str) -> None:
        """Audit hygiene: the literal placeholder value MUST NOT be echoed
        into the validation response. A value that *looks* like a placeholder
        in this test may be a near-miss real secret in production; reflecting
        it back to the operator surface is data leakage."""
        for check in result.checks:
            assert value not in check.detail, f"placeholder value leaked into check '{check.name}' detail"
        for error in result.errors:
            assert value not in error.message, "placeholder value leaked into error.message"
            if error.suggestion is not None:
                assert value not in error.suggestion, "placeholder value leaked into error.suggestion"

    def test_literal_placeholder_in_transform_api_key_rejected(self) -> None:
        """The exact S1A shape: an LLM transform whose ``api_key`` is a literal
        placeholder string passes 0 wired secret_refs and validates as
        ``is_valid: true`` today — this test pins the post-fix behavior.
        """
        state = _make_state(
            source_options={},
            nodes=(
                _make_node(
                    options={
                        "provider": "openrouter",
                        "model": "openai/gpt-4.1-nano",
                        "api_key": self._PLACEHOLDER,
                    }
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = _check(result, "secret_refs")
        assert secret_check.passed is False
        assert "api_key" in secret_check.detail
        # Structured ValidationError points at the offending node + field.
        api_key_errors = [e for e in result.errors if "api_key" in e.message]
        assert api_key_errors, "expected at least one error naming the api_key field"
        assert any(e.component_id == "test_node" for e in api_key_errors)
        assert any(e.component_type == "transform" for e in api_key_errors)
        # Downstream checks skipped — no point loading settings on a known-bad shape.
        assert any("Skipped" in c.detail for c in result.checks if c.name == "settings_load")
        # Settings load must NOT be invoked: the secret-shape gate fires first.
        mock_yaml_gen.generate_yaml.assert_not_called()
        # Audit hygiene.
        self._assert_value_redacted(result, value=self._PLACEHOLDER)

    def test_literal_placeholder_in_source_api_key_rejected(self) -> None:
        """Same defect on a source plugin's credential field."""
        state = _make_state(
            source_options={"api_key": "PLACEHOLDER_TOKEN"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        api_key_errors = [e for e in result.errors if "api_key" in e.message]
        assert any(e.component_id == "source" and e.component_type == "source" for e in api_key_errors)
        self._assert_value_redacted(result, value="PLACEHOLDER_TOKEN")

    def test_literal_placeholder_in_sink_password_rejected(self) -> None:
        """Suffix-matched secret field (``password``) on a sink."""
        state = _make_state(
            source_options={},
            outputs=(_make_output(options={"password": "fake-pwd"}, name="db_sink"),),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        sink_errors = [e for e in result.errors if "password" in e.message]
        assert any(e.component_id == "db_sink" and e.component_type == "sink" for e in sink_errors)
        self._assert_value_redacted(result, value="fake-pwd")

    def test_suffix_match_field_rejected(self) -> None:
        """Suffix heuristic: ``custom_token`` ends with ``_token`` — credential."""
        state = _make_state(
            source_options={"custom_token": "literal-token-string"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        assert any("custom_token" in e.message for e in result.errors)
        self._assert_value_redacted(result, value="literal-token-string")

    def test_nested_credential_field_rejected(self) -> None:
        """Walk recurses into nested option dicts — a credential anywhere is a
        credential."""
        state = _make_state(
            source_options={"auth": {"api_key": "BOGUS"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        assert any("api_key" in e.message for e in result.errors)
        self._assert_value_redacted(result, value="BOGUS")

    def test_env_marker_outside_inventory_rejected(self) -> None:
        """A ``${NAME}`` shape where NAME is NOT in the secret inventory means
        the user typed a placeholder that won't resolve. Same UX defect class
        as a literal string — flag it.
        """
        state = _make_state(
            source_options={"api_key": "${SOME_UNREGISTERED_NAME}"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        # No matching inventory entry — env-marker name unknown.
        secret_svc = FakeSecretService(available_refs=set(), inventory_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        assert _check(result, "secret_refs").passed is False
        assert any("api_key" in e.message for e in result.errors)
        # Audit hygiene: the env-marker text echoes a name the user typed; do
        # not reflect it back into the response either.
        self._assert_value_redacted(result, value="${SOME_UNREGISTERED_NAME}")

    def test_wired_secret_ref_passes(self) -> None:
        """Positive control: ``{"secret_ref": NAME}`` is the wired shape."""
        state = _make_state(
            source_options={"api_key": {"secret_ref": "REAL_KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs={"REAL_KEY"})

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
                secret_wiring_policy=_wiring_rules(("REAL_KEY", "source", "csv", "api_key")),
            )

        assert _check(result, "secret_refs").passed is True

    def test_textract_literal_credentials_are_rejected_and_redacted(self) -> None:
        state = _make_state(
            source_options={},
            nodes=(
                _make_node(
                    plugin="aws_textract_document_analysis",
                    options={
                        "region": "ap-southeast-2",
                        "auth_mode": "secret_refs",
                        "aws_access_key_id": self._TEXTRACT_ACCESS_ID,
                        "aws_secret_access_key": self._TEXTRACT_SECRET_KEY,
                        "aws_session_token": self._TEXTRACT_SESSION_TOKEN,
                        "bucket_field": "document_bucket",
                        "key_field": "document_key",
                        "feature_types": ["FORMS"],
                        "text_field": "textract_text",
                        "schema": {"mode": "observed"},
                    },
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        secret_svc = FakeSecretService(available_refs=set())

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = _check(result, "secret_refs")
        assert secret_check.passed is False
        for field_name in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token"):
            assert field_name in secret_check.detail
            assert any(field_name in error.message for error in result.errors)
        for value in (self._TEXTRACT_ACCESS_ID, self._TEXTRACT_SECRET_KEY, self._TEXTRACT_SESSION_TOKEN):
            self._assert_value_redacted(result, value=value)
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_textract_secret_refs_pass_secret_shape_validation(self) -> None:
        refs = {
            "aws_access_key_id": "TEST_TEXTRACT_ACCESS_KEY_ID",
            "aws_secret_access_key": "TEST_TEXTRACT_SECRET_ACCESS_KEY",
            "aws_session_token": "TEST_TEXTRACT_SESSION_TOKEN",
        }
        state = _make_state(
            source_options={},
            nodes=(
                _make_node(
                    plugin="aws_textract_document_analysis",
                    options={
                        "region": "ap-southeast-2",
                        "auth_mode": "secret_refs",
                        **{field: {"secret_ref": name} for field, name in refs.items()},
                        "bucket_field": "document_bucket",
                        "key_field": "document_key",
                        "feature_types": ["FORMS"],
                        "text_field": "textract_text",
                        "schema": {"mode": "observed"},
                    },
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set(refs.values()))

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
                secret_wiring_policy=_wiring_rules(
                    *((name, "transform", "aws_textract_document_analysis", field) for field, name in refs.items())
                ),
            )

        assert _check(result, "secret_refs").passed is True

    def test_secret_ref_in_non_credential_web_scrape_field_rejected(self) -> None:
        """A wired secret marker in wire-visible non-credential text is a leak."""
        state = _make_state(
            source_options={},
            nodes=(
                _make_node(
                    plugin="web_scrape",
                    options={
                        "url_field": "url",
                        "http": {
                            "abuse_contact": {"secret_ref": "ANY_SECRET"},
                            "scraping_reason": "research",
                            "allowed_hosts": "public_only",
                        },
                    },
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs={"ANY_SECRET"})

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = _check(result, "secret_refs")
        assert secret_check.passed is False
        assert "web_scrape" in secret_check.detail
        assert "http.abuse_contact" in secret_check.detail
        assert "ANY_SECRET" in secret_check.detail
        errors = [e for e in result.errors if "secret_ref" in e.message]
        assert errors
        assert any(e.component_id == "test_node" and e.component_type == "transform" for e in errors)
        assert any("credential-bearing fields" in e.message for e in errors)
        assert any("api_key" in e.message for e in errors)
        mock_yaml_gen.generate_yaml.assert_not_called()

    def test_database_sink_url_secret_ref_passes(self) -> None:
        """Database sink URL is a credential-bearing DSN field."""
        state = _make_state(
            source_options={},
            outputs=(
                _make_output(
                    name="db_out",
                    plugin="database",
                    options={
                        "url": {"secret_ref": "DATABASE_URL"},
                        "table": "audit_rows",
                        "schema": {"mode": "observed"},
                    },
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs={"DATABASE_URL"})

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
                secret_wiring_policy=_wiring_rules(("DATABASE_URL", "sink", "database", "url")),
            )

        assert _check(result, "secret_refs").passed is True

    def test_inventory_env_marker_passes(self) -> None:
        """Positive control: ``${NAME}`` with NAME in inventory is wired."""
        state = _make_state(
            source_options={"api_key": "${OPENROUTER_API_KEY}"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(
            available_refs={"OPENROUTER_API_KEY"},
            inventory_refs={"OPENROUTER_API_KEY"},
        )

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
                secret_wiring_policy=_wiring_rules(("OPENROUTER_API_KEY", "source", "csv", "api_key")),
            )

        assert _check(result, "secret_refs").passed is True

    def test_empty_string_in_credential_field_passes(self) -> None:
        """Empty string is "not provided" — not a fabricated literal. Settings
        load decides whether the field is required."""
        state = _make_state(
            source_options={"api_key": ""},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set())

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
            )

        assert _check(result, "secret_refs").passed is True

    def test_json_source_data_key_literal_passes(self) -> None:
        """Regression (elspeth-61f2c0732e): ``data_key`` is a structural JSON
        extraction key, not a credential — a literal value must not trip the
        fabricated_secret check and block /validate + /execute."""
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/data.json", "data_key": "results"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set())

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
            )

        secret_check = _check(result, "secret_refs")
        assert secret_check.passed is True, secret_check.detail
        assert not any(e.error_code == "fabricated_secret" for e in result.errors)

    def test_dataverse_alternate_key_literal_passes(self) -> None:
        """Regression (elspeth-61f2c0732e): ``alternate_key`` names the
        Dataverse upsert routing column — structural, never a credential."""
        state = _make_state(
            source_options={},
            outputs=(
                _make_output(
                    name="dv_out",
                    plugin="dataverse",
                    options={"alternate_key": "crabc_code"},
                ),
            ),
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set())

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
            )

        secret_check = _check(result, "secret_refs")
        assert secret_check.passed is True, secret_check.detail
        assert not any(e.error_code == "fabricated_secret" for e in result.errors)

    def test_non_credential_string_unaffected(self) -> None:
        """Literal strings in non-credential fields pass — only credential
        fields are scope of the fabrication check."""
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/data.csv", "delimiter": ","},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        secret_svc = FakeSecretService(available_refs=set())

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("invalid settings")
            result = validate_pipeline_for_trained_operator(
                state,
                settings,
                mock_yaml_gen,
                secret_service=secret_svc,
                user_id="user-1",
            )

        assert _check(result, "secret_refs").passed is True


class TestReservedNameSecretRefPreflight:
    """Regression: pipeline validation must report reserved-name refs as
    missing, not crash on the raise that used to fall out of
    ServerSecretStore.has_secret.

    Uses a real WebSecretService (not the FakeSecretService stand-in)
    because the regression lives in the production composition path:
    UserSecretStore.has_secret returns False → OR falls through to
    ServerSecretStore.has_secret → which used to raise for ELSPETH_*
    names, propagating out of WebSecretService.has_ref and turning this
    validation pass into an uncaught 500.
    """

    def test_elspeth_prefixed_secret_ref_surfaces_as_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Reserved-name ref must appear in missing_refs, not raise.

        The pipeline references {"secret_ref": "ELSPETH_FINGERPRINT_KEY"}.
        Validation should complete with is_valid=False and a
        missing_refs entry for that name — the same outcome as any
        other unresolvable ref.
        """
        import sqlalchemy as sa

        from elspeth.web.secrets.server_store import ServerSecretStore
        from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
        from elspeth.web.secrets.user_store import UserSecretStore
        from elspeth.web.sessions.models import metadata as session_metadata

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "validation-regression-fp-key")

        # Build a real session DB and real secret service wiring.
        db_path = tmp_path / "reserved_ref_validation.db"
        engine = sa.create_engine(f"sqlite:///{db_path}")
        session_metadata.create_all(engine)

        user_store = UserSecretStore(engine=engine, master_key="master-32-chars-minimum-length!!")
        # Empty allowlist — the reserved-name path is independent of allowlist,
        # but keeping it empty focuses the test on the reserved-name branch.
        server_store = ServerSecretStore(allowlist=())
        service = WebSecretService(user_store=user_store, server_store=server_store)
        resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )

        state = _make_state(
            source_options={"api_key": {"secret_ref": "ELSPETH_FINGERPRINT_KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)

        # Must NOT raise — regression would have surfaced as SecretNotFoundError
        # propagating out of has_ref inside the missing_refs comprehension.
        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=resolver,
            user_id="user-1",
        )

        assert result.is_valid is False
        secret_check = next(c for c in result.checks if c.name == "secret_refs")
        assert secret_check.passed is False
        assert "ELSPETH_FINGERPRINT_KEY" in secret_check.detail
        assert any("ELSPETH_FINGERPRINT_KEY" in e.message for e in result.errors)


class TestSecretRefResolutionBeforeSettingsLoad:
    """Regression: secret_ref markers must be resolved before settings loading.

    Without resolution, raw {"secret_ref": "NAME"} markers reach plugin
    instantiation and fail with PluginConfigError because plugin configs
    expect string values, not dicts.
    """

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_secret_refs_resolved_before_settings_load(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load_config: MagicMock,
    ) -> None:
        """When secrets are present, validation resolves them in-memory."""
        state = _make_state(
            source_options={"api_key": {"secret_ref": "MY_KEY"}},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        # The real generator's document for this state: the admitted site is a
        # position in it, so a hand-written document would not hold it.
        mock_yaml_gen.generate_yaml.return_value = generate_yaml(state)
        secret_svc = FakeSecretService(available_refs={"MY_KEY"})

        mock_settings = _fake_settings()
        mock_load_config.return_value = mock_settings
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle
        mock_graph = _runtime_graph_mock()
        mock_build_graph.return_value = mock_graph

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
            secret_wiring_policy=_wiring_rules(("MY_KEY", "source", "csv", "api_key")),
        )

        # In-memory dict loader was used after secret resolution; resolved
        # secrets are not serialized back through YAML.
        mock_load_config.assert_called_once()
        resolved_config = mock_load_config.call_args.args[0]
        (source,) = resolved_config["sources"].values()
        assert source["options"]["api_key"] == "fake"
        # Settings load check passed
        assert _check(result, "settings_load").passed is True

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_raw_env_marker_for_inventory_secret_resolves_before_settings_load(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load_config: MagicMock,
    ) -> None:
        """Exact ${NAME} markers for known secrets use resolver, not blind env expansion."""
        state = _make_state(
            source_options={"api_key": "${OPENROUTER_API_KEY}"},
        )
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = generate_yaml(state)
        secret_svc = FakeSecretService(available_refs={"OPENROUTER_API_KEY"})

        mock_settings = _fake_settings()
        mock_load_config.return_value = mock_settings
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle
        mock_graph = _runtime_graph_mock()
        mock_build_graph.return_value = mock_graph

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=secret_svc,
            user_id="user-1",
            secret_wiring_policy=_wiring_rules(("OPENROUTER_API_KEY", "source", "csv", "api_key")),
        )

        mock_load_config.assert_called_once()
        resolved_config = mock_load_config.call_args.args[0]
        (source,) = resolved_config["sources"].values()
        assert source["options"]["api_key"] == "fake"
        assert _check(result, "settings_load").passed is True

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_no_secrets_also_uses_in_memory_loader(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load_string: MagicMock,
    ) -> None:
        """Without secret refs, validation still uses load_settings_from_config_dict.

        Both paths (with and without secrets) load settings from the one
        bounded-loaded mapping through the same in-memory loader.
        """
        state = _make_state(source_options={"url": "https://example.com/data"})
        settings = _make_settings()
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = (
            "source:\n  plugin: csv\n  on_success: transform_in\n"
            "  on_validation_failure: discard\n  options:\n"
            "    url: https://example.com/data\n"
        )

        mock_settings = _fake_settings()
        mock_load_string.return_value = mock_settings
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle
        mock_graph = _runtime_graph_mock()
        mock_build_graph.return_value = mock_graph

        result = validate_pipeline_for_trained_operator(
            state,
            settings,
            mock_yaml_gen,
            secret_service=FakeSecretService(available_refs=set()),
            user_id="user-1",
        )

        # In-memory loader was used — same path as execution service
        mock_load_string.assert_called_once()
        assert _check(result, "settings_load").passed is True


class TestValidatePipelineRuntimePathResolution:
    @staticmethod
    def _loaded_config_from_settings_loader(mock_load: MagicMock) -> dict[str, Any]:
        call = mock_load.call_args
        if call.args:
            return cast(dict[str, Any], call.args[0])
        return cast(dict[str, Any], call.kwargs["config_dict"])

    def test_validate_pipeline_resolves_relative_source_and_sink_paths_before_settings_load(self) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="main",
                options={"path": "blobs/test-session/input.csv"},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="main",
                    plugin="csv",
                    options={"path": "outputs/out.csv"},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: csv
    on_success: main
    options:
      path: blobs/test-session/input.csv
      on_validation_failure: discard
sinks:
  main:
    plugin: csv
    options:
      path: outputs/out.csv
"""

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("stop after settings-load input capture")
            validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        parsed = self._loaded_config_from_settings_loader(mock_load)
        assert parsed["sources"]["primary"]["options"]["path"] == "/tmp/test_data/blobs/test-session/input.csv"
        assert parsed["sinks"]["main"]["options"]["path"] == "/tmp/test_data/outputs/test-session/out.csv"

    def test_validate_pipeline_preserves_absolute_paths_before_settings_load(self) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="main",
                options={"path": "/tmp/test_data/blobs/test-session/input.csv"},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="main",
                    plugin="csv",
                    options={"path": "/tmp/test_data/outputs/test-session/out.csv"},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: csv
    on_success: main
    options:
      path: /tmp/test_data/blobs/test-session/input.csv
      on_validation_failure: discard
sinks:
  main:
    plugin: csv
    options:
      path: /tmp/test_data/outputs/test-session/out.csv
"""

        with patch("elspeth.web.execution.validation.load_settings_from_config_dict") as mock_load:
            mock_load.side_effect = ValueError("stop after settings-load input capture")
            validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        parsed = self._loaded_config_from_settings_loader(mock_load)
        assert parsed["sources"]["primary"]["options"]["path"] == "/tmp/test_data/blobs/test-session/input.csv"
        assert parsed["sinks"]["main"]["options"]["path"] == "/tmp/test_data/outputs/test-session/out.csv"


class TestValidatePipelineRuntimeCheckBoundaries:
    def test_runtime_graph_validation_check_order_matches_named_constants(self) -> None:
        from elspeth.web.execution.preflight import (
            RUNTIME_CHECK_GRAPH_STRUCTURE,
            RUNTIME_CHECK_PLUGIN_INSTANTIATION,
            RUNTIME_CHECK_SCHEMA_COMPATIBILITY,
            RUNTIME_GRAPH_VALIDATION_CHECKS,
        )
        from elspeth.web.execution.schemas import VALIDATION_BLOCKING_CHECK_NAMES

        assert RUNTIME_GRAPH_VALIDATION_CHECKS == (
            RUNTIME_CHECK_PLUGIN_INSTANTIATION,
            RUNTIME_CHECK_GRAPH_STRUCTURE,
            RUNTIME_CHECK_SCHEMA_COMPATIBILITY,
        )
        assert tuple(_ALL_CHECKS) == VALIDATION_BLOCKING_CHECK_NAMES

    def test_validate_pipeline_success_surfaces_declared_runtime_graph_checks(self) -> None:
        from elspeth.web.execution.preflight import RUNTIME_GRAPH_VALIDATION_CHECKS

        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/input.csv"},
            outputs=(_make_output({"path": "/tmp/test_data/outputs/test-session/out.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: csv
    on_success: primary
    options:
      path: /tmp/test_data/blobs/test-session/input.csv
      on_validation_failure: discard
sinks:
  primary:
    plugin: csv
    options:
      path: /tmp/test_data/outputs/test-session/out.csv
"""
        fake_graph = _runtime_graph_mock()

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", return_value=_fake_settings()),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins", return_value=_FakeRuntimeBundle()) as mock_instantiate,
            patch("elspeth.web.execution.validation.build_runtime_graph", return_value=fake_graph),
            patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config", return_value=_fake_pipeline_config()),
        ):
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        passed_names = {check.name for check in result.checks if check.passed}
        assert set(RUNTIME_GRAPH_VALIDATION_CHECKS).issubset(passed_names)
        assert isinstance(mock_instantiate.call_args.kwargs["plugin_snapshot"], PluginAvailabilitySnapshot)
        fake_graph.validate.assert_called_once_with()
        fake_graph.validate_edge_compatibility.assert_called_once_with()

    def test_validate_pipeline_emits_checks_in_declared_order(self) -> None:
        # Regression guard for the *bug class*, not just one case: the physical
        # emission order of the blocking checks must match
        # VALIDATION_BLOCKING_CHECK_NAMES. A check appended at the wrong physical
        # spot leaves a later-declared gate's pass record ahead of an earlier-declared
        # gate, which corrupts the skipped-after-failure trail on any earlier
        # failure. The order-vs-constant test only checks the declared tuple; this
        # asserts the live emission sequence on a fully-passing pipeline.
        from elspeth.web.execution.schemas import VALIDATION_BLOCKING_CHECK_NAMES

        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/input.csv"},
            outputs=(_make_output({"path": "/tmp/test_data/outputs/test-session/out.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "sources: {}\nsinks: {}\n"
        fake_graph = _runtime_graph_mock()
        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", return_value=_fake_settings()),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins", return_value=_FakeRuntimeBundle()),
            patch("elspeth.web.execution.validation.build_runtime_graph", return_value=fake_graph),
            patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config", return_value=_fake_pipeline_config()),
        ):
            result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        declared_index = {name: i for i, name in enumerate(VALIDATION_BLOCKING_CHECK_NAMES)}
        emitted = [check.name for check in result.checks if check.name in declared_index]
        emitted_indices = [declared_index[name] for name in emitted]
        assert emitted_indices == sorted(emitted_indices), f"blocking checks emitted out of declared order: {emitted}"
        assert emitted.index("llm_base_url_policy") == emitted.index("blob_inline_refs") + 1
        assert emitted.index("web_fetch_resource_policy") == emitted.index("web_scrape_network_policy") + 1
        assert emitted.index("llm_tracing_policy") == emitted.index("llm_base_url_policy") + 1
        assert emitted.index("aws_s3_endpoint_url_policy") == emitted.index("llm_tracing_policy") + 1
        assert emitted.index("aws_s3_source_policy") == emitted.index("aws_s3_endpoint_url_policy") + 1
        assert emitted.index("web_scrape_network_policy") < emitted.index("llm_base_url_policy")

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_graph_structure_failure_uses_graph_check(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/input.csv"},
            outputs=(_make_output({"path": "/tmp/test_data/outputs/test-session/out.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: csv
    on_success: primary
    options:
      path: /tmp/test_data/blobs/test-session/input.csv
      on_validation_failure: discard
sinks:
  primary:
    plugin: csv
    options:
      path: /tmp/test_data/outputs/test-session/out.csv
"""
        fake_settings = _fake_settings()
        fake_graph = _runtime_graph_mock(validate_side_effect=GraphValidationError("bad graph"))
        mock_load.return_value = fake_settings
        mock_instantiate.return_value = _FakeRuntimeBundle()
        mock_build_graph.return_value = fake_graph

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "graph_structure").passed is False
        assert any(check.name == "schema_compatibility" and not check.passed for check in result.checks)
        fake_graph.validate_edge_compatibility.assert_not_called()

    @patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    def test_schema_failure_uses_schema_check(
        self,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
        mock_assemble: MagicMock,
    ) -> None:
        state = _make_state(
            source_options={"path": "/tmp/test_data/blobs/test-session/input.csv"},
            outputs=(_make_output({"path": "/tmp/test_data/outputs/test-session/out.csv"}),),
        )
        settings = _make_settings(data_dir="/tmp/test_data")
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = """
sources:
  primary:
    plugin: csv
    on_success: primary
    options:
      path: /tmp/test_data/blobs/test-session/input.csv
      on_validation_failure: discard
sinks:
  primary:
    plugin: csv
    options:
      path: /tmp/test_data/outputs/test-session/out.csv
"""
        fake_settings = _fake_settings()
        fake_graph = _runtime_graph_mock(edge_validation_side_effect=GraphValidationError("schema mismatch"))
        mock_load.return_value = fake_settings
        mock_instantiate.return_value = _FakeRuntimeBundle()
        mock_build_graph.return_value = fake_graph
        mock_assemble.return_value = _fake_pipeline_config()

        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "graph_structure").passed is True
        assert _check(result, "route_target_resolution").passed is True
        assert _check(result, "schema_compatibility").passed is False
        _assert_complete_failure_ledger(result, "schema_compatibility")
        assert [check.name for check in result.checks[-3:]] == [
            "state_exists",
            "advisor_signoff",
            "proof_diagnostics",
        ]


class TestEdgeContractFailureFormatting:
    """Tier 1.5 final hardening — composer LLM-actionable preflight error format.

    The cohort report 2026-05-07 identified intermediate-edge schema-contract
    drift as the dominant pre-existing failure mode (e.g. WebScrapeOutput.fetch_status:int
    vs LineExplodeInput.fetch_status:str|None on a model-overdeclared consumer
    schema). The structural fix preserves CompatibilityResult through the
    GraphValidationError → ValidationError translation so the error message
    surfaced to the composer LLM is named, per-field, and points at concrete
    tool-call shapes.

    These tests pin the message and suggestion shapes so prose drift is
    visible in PRs. The exact wording is allowed to evolve, but the contract
    points (named producer/consumer node IDs, per-field detail, both fix
    options, patch_node_options arguments) are load-bearing.
    """

    @staticmethod
    def _make_edge_error(
        *,
        from_node_id: str = "web_scrape_a1b2c3",
        to_node_id: str = "line_explode_d4e5f6",
        producer_schema_name: str = "WebScrapeOutput",
        consumer_schema_name: str = "LineExplodeInput",
        missing_fields: tuple[str, ...] = (),
        type_mismatches: tuple[tuple[str, str, str], ...] = (),
        extra_fields: tuple[str, ...] = (),
        constraint_mismatches: tuple[tuple[str, str], ...] = (),
        from_component_type: str | None = None,
    ) -> EdgeContractError:
        result = CompatibilityResult(
            compatible=False,
            missing_fields=missing_fields,
            type_mismatches=type_mismatches,
            extra_fields=extra_fields,
            constraint_mismatches=constraint_mismatches,
        )
        return EdgeContractError(
            f"Edge from '{from_node_id}' to '{to_node_id}' invalid",
            from_node_id=from_node_id,
            to_node_id=to_node_id,
            producer_schema_name=producer_schema_name,
            consumer_schema_name=consumer_schema_name,
            compatibility_result=result,
            component_type="transform",
            from_component_type=from_component_type,
        )

    def test_edge_contract_error_is_graph_validation_error(self) -> None:
        """Subclass: existing catch-GraphValidationError sites keep working."""
        exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        assert isinstance(exc, GraphValidationError)
        # component_id is the consumer (preserves existing semantics).
        assert exc.component_id == "line_explode_d4e5f6"
        assert exc.component_type == "transform"

    def test_edge_contract_error_carries_structured_fields(self) -> None:
        exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        assert exc.from_node_id == "web_scrape_a1b2c3"
        assert exc.to_node_id == "line_explode_d4e5f6"
        assert exc.producer_schema_name == "WebScrapeOutput"
        assert exc.consumer_schema_name == "LineExplodeInput"
        assert exc.compatibility_result.compatible is False
        assert exc.compatibility_result.type_mismatches == (("fetch_status", "str | None", "int"),)

    # ── Captured-RED scenario regression ─────────────────────────────────

    def test_format_captured_red_type_mismatch_names_nodes_and_field(self) -> None:
        """The exact captured-RED case from session 20260506T160557Z."""
        exc = self._make_edge_error(
            from_node_id="transform_fetch_rules_46d77f2bcb4a",
            to_node_id="transform_split_lines_c3322ba122ca",
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        message, _suggestion = _format_edge_contract_failure(exc)

        # Both nodes named (the model uses these as node_id= arguments).
        assert "transform_fetch_rules_46d77f2bcb4a" in message
        assert "transform_split_lines_c3322ba122ca" in message
        # Schema names surfaced (informational).
        assert "WebScrapeOutput" in message
        assert "LineExplodeInput" in message
        # Per-field detail with data-flow nomenclature.
        assert "fetch_status" in message
        assert "consumer requires 'str | None'" in message
        assert "producer emits 'int'" in message
        # Producer/consumer roles labelled at the top (not just field-level).
        assert "producer node 'transform_fetch_rules_46d77f2bcb4a'" in message
        assert "consumer node 'transform_split_lines_c3322ba122ca'" in message

    def test_suggestion_lists_both_options_with_node_ids(self) -> None:
        exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        suggestion = _build_edge_contract_suggestion(exc)

        # Option (a): patch consumer.
        assert "(a)" in suggestion
        assert "patch_node_options(node_id='line_explode_d4e5f6'" in suggestion
        # Option (b): patch producer.
        assert "(b)" in suggestion
        assert "patch_node_options(node_id='web_scrape_a1b2c3'" in suggestion
        # Steers toward (a) — most failures are consumer over-declaration.
        assert "Try option (a) first" in suggestion or "option (a) first" in suggestion

    def test_suggestion_names_type_coerce_for_producer_any_mismatch(self) -> None:
        """Declared-narrower-than-producer-any steers to type_coerce, not widening.

        Session 891b7b1e (elspeth-8762d9b666): faced with an Any/str edge
        mismatch, the planner widened the consumer AND the sink to 'any'
        because the suggestion offered only consumer-side relaxation. When
        the producer emits 'Any', the narrowing remedy must be named.
        """
        exc = self._make_edge_error(
            type_mismatches=(("category", "str", "Any"),),
        )
        suggestion = _build_edge_contract_suggestion(exc)

        assert "type_coerce" in suggestion
        assert "'category'" in suggestion
        # The remedy keeps the consumer's declared type rather than erasing it.
        assert "narrower declared" in suggestion

    def test_suggestion_omits_type_coerce_when_producer_type_is_concrete(self) -> None:
        """A concrete-vs-concrete mismatch keeps the plain two-option menu."""
        exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        suggestion = _build_edge_contract_suggestion(exc)

        assert "type_coerce" not in suggestion

    def test_suggestion_maps_dag_transform_ids_to_composer_node_ids(self) -> None:
        exc = self._make_edge_error(
            from_node_id="source_csv_a1b2c3",
            to_node_id="transform_split_lines_d4e5f6",
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(
                NodeSpec(
                    id="split_lines",
                    node_type="transform",
                    plugin="line_explode",
                    input="source_out",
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
            outputs=(_make_output(name="results"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_a1b2c3",),
            node_configs={"source_csv_a1b2c3": {"source_name": "source"}},
            transform_id_map={0: "transform_split_lines_d4e5f6"},
            transform_name_id_map={"split_lines": "transform_split_lines_d4e5f6"},
            sink_id_map={"results": "sink_results_f7g8h9"},
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        assert "patch_node_options(node_id='split_lines'" in suggestion
        assert "patch_node_options(node_id='transform_split_lines_d4e5f6'" not in suggestion
        assert "patch_source_options(patch={'schema': {...}})" in suggestion
        assert "patch_node_options(node_id='source_csv_a1b2c3'" not in suggestion

    def test_suggestion_maps_multi_source_dag_ids_to_named_source_patch_tool(self) -> None:
        exc = self._make_edge_error(
            from_node_id="source_csv_refunds_a1b2c3",
            to_node_id="transform_normalize_d4e5f6",
            missing_fields=("refund_id",),
        )
        orders = _make_source({"schema": {"mode": "observed"}})
        refunds = SourceSpec(
            plugin="csv",
            on_success="normalize",
            options={"schema": {"mode": "observed"}},
            on_validation_failure="discard",
        )
        state = CompositionState(
            sources={"orders": orders, "refunds": refunds},
            nodes=(
                NodeSpec(
                    id="normalize",
                    node_type="transform",
                    plugin="field_mapper",
                    input="normalize",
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
            outputs=(_make_output(name="results"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_orders_z9y8x7", "source_csv_refunds_a1b2c3"),
            node_configs={
                "source_csv_orders_z9y8x7": {"source_name": "orders"},
                "source_csv_refunds_a1b2c3": {"source_name": "refunds"},
            },
            transform_id_map={0: "transform_normalize_d4e5f6"},
            transform_name_id_map={"normalize": "transform_normalize_d4e5f6"},
            sink_id_map={"results": "sink_results_f7g8h9"},
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        graph.get_source.assert_not_called()
        assert "source 'refunds' (csv)" in suggestion
        # A missing-fields failure with a SOURCE producer leads with the
        # concrete guarantee declaration (elspeth-d39ec0c4d9), seeded from the
        # sorted missing fields and carrying the completeness warning.
        assert (
            "patch_source_options(source_name='refunds', patch={'schema': {'mode': 'observed', 'guaranteed_fields': ['refund_id']}})"
            in suggestion
        )
        assert "COMPLETE claim" in suggestion
        assert "patch_node_options(node_id='source_csv_refunds_a1b2c3'" not in suggestion

    def test_suggestion_maps_dag_sink_ids_to_output_patch_tool(self) -> None:
        exc = self._make_edge_error(
            from_node_id="transform_clean_text_a1b2c3",
            to_node_id="sink_results_d4e5f6",
            missing_fields=("content",),
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(
                NodeSpec(
                    id="clean_text",
                    node_type="transform",
                    plugin="field_mapper",
                    input="source_out",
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
            outputs=(_make_output(name="results"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_z9y8x7",),
            node_configs={"source_csv_z9y8x7": {"source_name": "source"}},
            transform_id_map={0: "transform_clean_text_a1b2c3"},
            transform_name_id_map={"clean_text": "transform_clean_text_a1b2c3"},
            sink_id_map={"results": "sink_results_d4e5f6"},
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        assert "patch_output_options(sink_name='results'" in suggestion
        assert "patch_node_options(node_id='sink_results_d4e5f6'" not in suggestion
        assert "patch_node_options(node_id='clean_text'" in suggestion

    def test_row_union_producer_suggests_patching_real_downstream_consumer(self) -> None:
        exc = self._make_edge_error(
            from_node_id="row_union_variant_union_a1b2c3",
            to_node_id="transform_consume_d4e5f6",
            missing_fields=("variant",),
        )
        union = NodeSpec(
            id="variant_union",
            node_type="row_union",
            plugin=None,
            input="control_done",
            on_success="unioned_rows",
            on_error=None,
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches={"control": "control_done", "treatment": "treatment_done"},
            policy=None,
            merge=None,
        )
        consumer = NodeSpec(
            id="consume",
            node_type="transform",
            plugin="field_mapper",
            input="unioned_rows",
            on_success="results",
            on_error="discard",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(union, consumer),
            outputs=(_make_output(name="results"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_z9y8x7",),
            node_configs={"source_csv_z9y8x7": {"source_name": "source"}},
            transform_id_map={0: "transform_consume_d4e5f6"},
            transform_name_id_map={"consume": "transform_consume_d4e5f6"},
            sink_id_map={"results": "sink_results_f7g8h9"},
            row_union_id_map={"variant_union": "row_union_variant_union_a1b2c3"},
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        assert "plugin-free row_union 'variant_union'" in suggestion
        assert "patch_node_options(node_id='consume'" in suggestion
        assert "patch_node_options(node_id='variant_union'" not in suggestion
        assert "patch_node_options(node_id='row_union_variant_union_a1b2c3'" not in suggestion

    def test_row_union_consumer_suggests_patching_real_branch_producer(self) -> None:
        exc = self._make_edge_error(
            from_node_id="transform_control_path_a1b2c3",
            to_node_id="row_union_variant_union_d4e5f6",
            missing_fields=("variant",),
        )
        control_path = NodeSpec(
            id="control_path",
            node_type="transform",
            plugin="field_mapper",
            input="control",
            on_success="control_done",
            on_error="discard",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        union = NodeSpec(
            id="variant_union",
            node_type="row_union",
            plugin=None,
            input="control_done",
            on_success="unioned_rows",
            on_error=None,
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches={"control": "control_done", "treatment": "treatment_done"},
            policy=None,
            merge=None,
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(control_path, union),
            outputs=(_make_output(name="unioned_rows"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_z9y8x7",),
            node_configs={"source_csv_z9y8x7": {"source_name": "source"}},
            transform_id_map={0: "transform_control_path_a1b2c3"},
            transform_name_id_map={"control_path": "transform_control_path_a1b2c3"},
            sink_id_map={"unioned_rows": "sink_results_f7g8h9"},
            row_union_id_map={"variant_union": "row_union_variant_union_d4e5f6"},
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        assert "plugin-free row_union 'variant_union'" in suggestion
        assert "patch_node_options(node_id='control_path'" in suggestion
        assert "patch_node_options(node_id='variant_union'" not in suggestion
        assert "patch_node_options(node_id='row_union_variant_union_d4e5f6'" not in suggestion

    def test_row_union_producer_advice_survives_build_time_without_a_graph(self) -> None:
        """elspeth-41bcaa882e: the missing-fields family fires during graph BUILD.

        There the graph does not exist, so DAG-id → composer-component
        resolution degrades and the producer's row_union-ness can only come
        from the raise site via ``from_component_type``. The suggestion must
        still steer to the real downstream consumer instead of falling back
        to generic advice that tells the model to patch a plugin-free node.
        """
        exc = self._make_edge_error(
            from_node_id="row_union_variant_union_a1b2c3",
            to_node_id="transform_consume_d4e5f6",
            missing_fields=("variant",),
            from_component_type="row_union",
        )

        suggestion = _build_edge_contract_suggestion(exc, state=None, graph=None)

        assert "plugin-free row_union" in suggestion
        assert "patch_node_options(node_id='transform_consume_d4e5f6'" in suggestion
        assert "patch_node_options(node_id='row_union_variant_union_a1b2c3'" not in suggestion

    def test_suggestion_for_type_mismatch_mentions_changing_declared_type(self) -> None:
        exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        suggestion = _build_edge_contract_suggestion(exc)
        assert "declared field type" in suggestion or "Change the declared field type" in suggestion

    def test_suggestion_for_missing_fields_mentions_dropping_required(self) -> None:
        exc = self._make_edge_error(
            missing_fields=("content",),
        )
        suggestion = _build_edge_contract_suggestion(exc)
        # The advice names BOTH declaration surfaces (elspeth-41bcaa882e):
        # the requirement set merges the required_input_fields option and
        # schema.required_fields, and g08's wrong-key text stranded repair.
        assert "Drop the missing required fields" in suggestion
        assert "schema.required_fields" in suggestion
        assert "required_input_fields" in suggestion

    def test_suggestion_for_extra_fields_mentions_flexible_mode(self) -> None:
        exc = self._make_edge_error(
            extra_fields=("debug_field",),
        )
        suggestion = _build_edge_contract_suggestion(exc)
        # Flexible mode is the canonical fix for extra-field rejection.
        assert "'flexible'" in suggestion
        # "'flexible'" alone is vacuous for the extras branch — an unconditional
        # bullet carries it too, so deleting the branch would not fail this test.
        # The clause below is emitted only by the extras branch.
        assert "so it accepts the producer's extra fields" in suggestion

    def test_combined_missing_and_extras_suggestion_renders_both_bullets(self) -> None:
        """The per-category bullets are additive, not a first-match chain.

        A consumer can over-declare required fields AND forbid the producer's
        extras at once; collapsing the if-chain to elif would silently drop the
        second repair, leaving the model to fix half the edge and retry.
        """
        exc = self._make_edge_error(
            missing_fields=("content",),
            extra_fields=("debug_field",),
        )
        suggestion = _build_edge_contract_suggestion(exc)
        assert "Drop the missing required fields" in suggestion
        assert "so it accepts the producer's extra fields" in suggestion

    # ── All issue categories ─────────────────────────────────────────────

    def test_missing_fields_block_present_when_applicable(self) -> None:
        exc = self._make_edge_error(missing_fields=("content", "fingerprint"))
        message, _ = _format_edge_contract_failure(exc)
        assert "Missing required fields" in message
        assert "'content'" in message
        assert "'fingerprint'" in message

    def test_constraint_mismatches_block_present_when_applicable(self) -> None:
        exc = self._make_edge_error(
            constraint_mismatches=(("price", "consumer requires finite floats"),),
        )
        message, _ = _format_edge_contract_failure(exc)
        assert "Constraint mismatches" in message
        assert "'price'" in message
        assert "consumer requires finite floats" in message

    def test_extra_fields_block_present_when_applicable(self) -> None:
        exc = self._make_edge_error(extra_fields=("debug_field",))
        message, _ = _format_edge_contract_failure(exc)
        assert "Extra fields forbidden by consumer" in message
        assert "'debug_field'" in message

    def test_combined_issue_categories_all_appear(self) -> None:
        exc = self._make_edge_error(
            missing_fields=("content",),
            type_mismatches=(("count", "int", "str"),),
            extra_fields=("debug",),
            constraint_mismatches=(("price", "consumer requires finite floats"),),
        )
        message, _ = _format_edge_contract_failure(exc)
        assert "Missing required fields" in message
        assert "Type mismatches" in message
        assert "Constraint mismatches" in message
        assert "Extra fields forbidden by consumer" in message

    # ── End-to-end through validate_pipeline_for_trained_operator ─────────────────────────────

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    @patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
    def test_edge_contract_error_produces_rich_validation_error(
        self,
        mock_assemble: MagicMock,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        """validate_pipeline_for_trained_operator must surface the rich message + suggestion when
        graph.validate_edge_compatibility() raises EdgeContractError."""
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_load.return_value = _fake_settings()
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        edge_exc = self._make_edge_error(
            type_mismatches=(("fetch_status", "str | None", "int"),),
        )
        mock_graph = _runtime_graph_mock(edge_validation_side_effect=edge_exc)
        mock_build_graph.return_value = mock_graph
        mock_assemble.return_value = _fake_pipeline_config()

        # source_options=None: the test exercises the rich-suggestion fall-back
        # path (``_edge_patch_target_for_node_id`` returns
        # ``_node_schema_patch_target`` when the targets dict is empty), so
        # the state must have no source. The default ``_make_state()`` now
        # adds a placeholder source to bypass the ``empty_pipeline``
        # short-circuit at the top of ``validate_pipeline_for_trained_operator``; that source
        # would populate the targets dict and route the lookup through
        # ``_unmapped_schema_patch_target`` instead — emitting a
        # ``get_pipeline_state`` suggestion rather than the expected
        # ``patch_node_options`` one.
        state = _make_state(source_options=None, nodes=(_make_node(),))
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert _check(result, "schema_compatibility").passed is False
        # Exactly one error emitted from the schema-compat path.
        assert len(result.errors) == 1
        err = result.errors[0]
        # Rich multi-line message — not the legacy single-line str(exc).
        assert "producer node" in err.message
        assert "consumer node" in err.message
        assert "fetch_status" in err.message
        # Suggestion populated with concrete tool-call shapes.
        assert err.suggestion is not None
        assert "patch_node_options" in err.suggestion
        # Component attribution preserved.
        assert err.component_id == "line_explode_d4e5f6"
        assert err.component_type == "transform"

    @patch("elspeth.web.execution.validation.load_settings_from_config_dict")
    @patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
    @patch("elspeth.web.execution.validation.build_runtime_graph")
    @patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
    def test_plain_graph_validation_error_falls_back_to_legacy_format(
        self,
        mock_assemble: MagicMock,
        mock_build_graph: MagicMock,
        mock_instantiate: MagicMock,
        mock_load: MagicMock,
    ) -> None:
        """Non-edge-contract GraphValidationError keeps legacy str(exc)
        message and suggestion=None (other failure modes don't have
        structured per-field detail to enrich from)."""
        mock_yaml_gen = MagicMock(spec=YamlGenerator)
        mock_yaml_gen.generate_yaml.return_value = "source:\n  plugin: csv_source\n  options: {}"
        mock_load.return_value = _fake_settings()
        mock_bundle = _FakeRuntimeBundle()
        mock_instantiate.return_value = mock_bundle

        # Plain GraphValidationError — not the EdgeContractError subclass.
        mock_graph = _runtime_graph_mock(
            edge_validation_side_effect=GraphValidationError(
                "some other graph problem",
                component_id="node_x",
                component_type="transform",
            )
        )
        mock_build_graph.return_value = mock_graph
        mock_assemble.return_value = _fake_pipeline_config()

        state = _make_state()
        settings = _make_settings()
        result = validate_pipeline_for_trained_operator(state, settings, mock_yaml_gen)

        assert result.is_valid is False
        assert len(result.errors) == 1
        err = result.errors[0]
        # Legacy single-line message preserved.
        assert err.message == "some other graph problem"
        # No suggestion synthesized (we don't have structured fields to use).
        assert err.suggestion is None


class TestPluginPolicySuggestions:
    """A policy finding's suggestion must describe a repair for THAT finding.

    All four stages once shared "Choose an available plugin or repair the
    required control path". For a coverage failure the first half is wrong
    advice — the control plugin IS available and selected; the graph routes
    around it. And within the coverage stage the repair depends on the
    finding's reason/role, not the stage: the on_error/'discard' advice for
    an output-side error-route conflict is wrong advice for an
    input-domination (prompt_shield) finding, whose repair is interposing the
    shield upstream. Coverage findings therefore carry a per-finding
    suggestion (composed in ``_control_coverage_finding``); the seam here
    must pass it through verbatim and fall back to the shared default only
    when a finding carries none.
    """

    def test_finding_suggestion_passes_through_to_validation_error(self) -> None:
        """Input-domination coverage failure surfaces the interpose-upstream advice."""
        from elspeth.web.dependencies import create_catalog_service

        unrestricted = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
        snapshot = PluginAvailabilitySnapshot.create(
            policy_hash="required-control-policy",
            principal_scope="local:alice",
            available=unrestricted.available,
            unavailable=(),
            selected=unrestricted.selected,
            usable_profile_aliases=(),
            selected_profile_aliases=(),
            control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),),
            binding_generation_fingerprint="required-control-generation",
        )
        state = _make_state(
            nodes=(
                _make_node(
                    plugin="llm",
                    options={"prompt_template": "Assess {{ row.ticket_id }}", "required_input_fields": ["ticket_id"]},
                ),
            ),
            outputs=(_make_output(),),
        )

        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
        )

        assert result.is_valid is False
        assert result.errors[0].error_code == "required_control_coverage"
        suggestion = result.errors[0].suggestion
        assert suggestion is not None
        # The direct-placement branch, not the on_error branch.
        assert "directly before 'test_node'" in suggestion
        assert "after 'source'" in suggestion
        assert "on_error" not in suggestion
        assert "Choose an available plugin" not in suggestion

    def test_suggestionless_findings_keep_the_shared_remediation(self) -> None:
        """Stages whose findings carry no per-finding suggestion use the default."""
        from elspeth.web.dependencies import create_catalog_service
        from elspeth.web.execution.validation import _DEFAULT_PLUGIN_POLICY_SUGGESTION

        catalog = create_catalog_service()
        unrestricted = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        disabled = PluginId("sink", "database")
        snapshot = PluginAvailabilitySnapshot.create(
            policy_hash="validation-policy",
            principal_scope="local:alice",
            available=unrestricted.available - {disabled},
            unavailable=(PluginAvailability(disabled, PluginUnavailableReason.NOT_AUTHORIZED),),
            selected=unrestricted.selected,
            usable_profile_aliases=(),
            selected_profile_aliases=(),
            binding_generation_fingerprint="validation-policy-generation",
        )
        state = _make_state(outputs=(_make_output(plugin="database"),))

        result = validate_pipeline_for_trained_operator(
            state,
            _make_settings(),
            _FakeYamlGenerator(),
            plugin_snapshot=snapshot,
            profile_registry=MagicMock(spec=OperatorProfileRegistry),
        )

        assert result.is_valid is False
        assert result.errors[0].error_code == "plugin_not_enabled"
        assert result.errors[0].suggestion == _DEFAULT_PLUGIN_POLICY_SUGGESTION


class TestValidatePipelineStateShapeMaterialization:
    """A rehydrated state that cannot be lowered to YAML is a verdict, not a 500.

    Restore rejects malformed storage, but can admit a current-format draft
    whose graph Stage 1 would reject. Validation runs no Stage-1 pass before
    materialization, so controlled lowering refusals for these drafts belong
    in the ledger. A genuine bug inside the generator still propagates.
    """

    @staticmethod
    def _base_state_dict(source_path: str) -> dict[str, Any]:
        """A fully valid minimal pipeline in persisted-session (to_dict) shape."""
        return {
            "version": 1,
            "sources": {
                "source": {
                    "plugin": "csv",
                    "on_success": "transform_in",
                    "options": {"path": source_path, "schema": {"mode": "observed"}},
                    "on_validation_failure": "discard",
                }
            },
            "nodes": [
                {
                    "id": "test_node",
                    "node_type": "transform",
                    "plugin": "value_transform",
                    "input": "transform_in",
                    "on_success": "primary",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "operations": [{"target": "total", "expression": "row['a'] + row['b']"}],
                    },
                }
            ],
            "edges": [],
            "outputs": [
                {
                    "name": "primary",
                    "plugin": "csv",
                    "options": {"path": "outputs/out.csv", "schema": {"mode": "observed"}},
                    "on_write_failure": "discard",
                }
            ],
            "metadata": {"name": "State Shape Pipeline", "description": ""},
        }

    @pytest.fixture
    def state_dict_and_settings(self, tmp_path: Path) -> tuple[dict[str, Any], WebSettings]:
        blob_dir = tmp_path / "blobs" / "test-session"
        blob_dir.mkdir(parents=True)
        source_csv = blob_dir / "in.csv"
        source_csv.write_text("a,b\n1,2\n")
        return self._base_state_dict(str(source_csv)), _make_settings(data_dir=str(tmp_path))

    def test_state_shape_base_state_is_green_control(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        """Probe validity: the shared base validates green with every check executed.

        Without this, a base that goes red for an unrelated reason turns the
        poisoned-shape tests below into dirty probes that assert nothing.
        """
        state_dict, settings = state_dict_and_settings

        result = validate_pipeline_for_web_principal(CompositionState.from_dict(state_dict), settings, yaml_generator_module)

        assert result.is_valid is True
        assert all(check.passed for check in result.checks)
        assert _check(result, "schema_compatibility").passed is True

    # Each fixture below is admitted by the stored reader but exercises a
    # draft graph that cannot be materialized.

    @staticmethod
    def _poison_gate_condition(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "g1",
                "node_type": "gate",
                "plugin": None,
                "input": "results",
                "on_success": None,
                "on_error": "discard",
                "options": {},
                "routes": {"true": "sink_in"},
            }
        )

    @staticmethod
    def _poison_gate_routes(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "g1",
                "node_type": "gate",
                "plugin": None,
                "input": "results",
                "on_success": None,
                "on_error": "discard",
                "options": {},
                "condition": "row['a'] > 0",
            }
        )

    @staticmethod
    def _poison_coalesce_branches(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "c1",
                "node_type": "coalesce",
                "plugin": None,
                "input": "results",
                "on_success": "sink_in",
                "on_error": None,
                "options": {},
                "policy": "first_win",
                "merge": "union",
            }
        )

    @staticmethod
    def _poison_row_union_branches(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "r1",
                "node_type": "row_union",
                "plugin": None,
                "input": "results",
                "on_success": "sink_in",
                "on_error": None,
                "options": {},
            }
        )

    @staticmethod
    def _poison_transform_on_error(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"][0]["on_error"] = None

    @staticmethod
    def _poison_aggregation_on_error(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "agg1",
                "node_type": "aggregation",
                "plugin": "batch_stats",
                "input": "results",
                "on_success": "sink_in",
                "on_error": None,
                "options": {},
            }
        )

    @staticmethod
    def _poison_queue_input(state_dict: dict[str, Any]) -> None:
        state_dict["nodes"].append(
            {
                "id": "q1",
                "node_type": "queue",
                "plugin": None,
                "input": "not_q1",
                "on_success": None,
                "on_error": None,
                "options": {},
            }
        )

    @pytest.mark.parametrize(
        "poison",
        [
            pytest.param(_poison_gate_condition, id="gate_condition"),
            pytest.param(_poison_gate_routes, id="gate_routes"),
            pytest.param(_poison_coalesce_branches, id="coalesce_branches"),
            pytest.param(_poison_row_union_branches, id="row_union_branches"),
            pytest.param(_poison_transform_on_error, id="transform_on_error"),
            pytest.param(_poison_aggregation_on_error, id="aggregation_on_error"),
            pytest.param(_poison_queue_input, id="queue_input"),
        ],
    )
    def test_rehydrated_state_shape_defect_is_red_verdict_not_crash(
        self,
        poison: Callable[[dict[str, Any]], None],
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        state_dict, settings = state_dict_and_settings
        poison(state_dict)

        result = validate_pipeline_for_web_principal(CompositionState.from_dict(state_dict), settings, yaml_generator_module)

        assert result.is_valid is False
        _assert_complete_failure_ledger(result, "blob_inline_refs")
        assert [error.error_code for error in result.errors] == ["state_shape_materialization"]

    def test_stored_unknown_node_kind_is_refused_before_materialization(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        state_dict, _ = state_dict_and_settings
        state_dict["nodes"][0]["node_type"] = "flux_capacitor"

        with pytest.raises(CompositionRestoreError, match=r"node\.node_type must be a known composer node kind"):
            CompositionState.from_dict(state_dict)

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("lowering drift simulated"),
            KeyError("condition"),
            ValueError("not a lowering error"),
        ],
        ids=["runtime_error", "bare_key_error", "bare_value_error"],
    )
    def test_generator_internal_error_still_propagates_as_500(
        self,
        exc: Exception,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        """Catch tightness: only the typed lowering error becomes a verdict.

        Widening the seam back to ``(KeyError, ValueError)`` — or to
        ``Exception`` — would convert a genuine generator bug into a red verdict
        the author is told to repair, and the misclassification would be
        indistinguishable from a real authoring defect in the ledger.
        """
        state_dict, settings = state_dict_and_settings

        class _RaisingYamlGenerator:
            def generate_yaml(self, state: CompositionState) -> str:
                raise exc

        with pytest.raises(type(exc)):
            validate_pipeline_for_web_principal(CompositionState.from_dict(state_dict), settings, _RaisingYamlGenerator())

    @staticmethod
    def _with_authored_coalesce(state_dict: dict[str, Any]) -> CompositionState:
        state = CompositionState.from_dict(state_dict)
        coalesce = replace(
            state.nodes[0],
            id="c1",
            node_type="coalesce",
            plugin=None,
            input="results",
            on_success="sink_in",
            on_error=None,
            options={},
            branches={"b1": "results"},
        )
        return replace(state, nodes=(*state.nodes, coalesce))

    @pytest.mark.parametrize("missing", ["merge", "policy"])
    def test_stored_coalesce_missing_a_default_is_refused(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
        missing: str,
    ) -> None:
        state_dict, _ = state_dict_and_settings
        payload = self._with_authored_coalesce(state_dict).to_dict()
        incomplete = dict(payload["nodes"][-1])
        del incomplete[missing]

        with pytest.raises(CompositionNormalizationMismatchError, match="must carry its explicit policy and merge"):
            CompositionState.from_dict({**payload, "nodes": [*payload["nodes"][:-1], incomplete]})

    def test_authored_coalesce_defaults_survive_storage_and_materialization(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        """Writing authored defaults must not rely on the stored reader or lowerer to invent them."""
        state_dict, settings = state_dict_and_settings
        authored = self._with_authored_coalesce(state_dict)
        assert (authored.nodes[-1].merge, authored.nodes[-1].policy) == ("union", "require_all")
        payload = authored.to_dict()
        assert (payload["nodes"][-1]["merge"], payload["nodes"][-1]["policy"]) == ("union", "require_all")
        restored = CompositionState.from_dict(payload)
        (lowered,) = yaml_generator_module.generate_pipeline_dict(restored)["coalesce"]
        assert (lowered["merge"], lowered["policy"]) == ("union", "require_all")

        result = validate_pipeline_for_web_principal(restored, settings, yaml_generator_module)

        assert _check(result, "blob_inline_refs").passed is True
        assert [error.error_code for error in result.errors] != ["state_shape_materialization"]

    def test_state_shape_failure_detail_carries_guard_message(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
    ) -> None:
        """The verdict is only useful if it names what to repair."""
        state_dict, settings = state_dict_and_settings
        self._poison_transform_on_error(state_dict)

        result = validate_pipeline_for_web_principal(CompositionState.from_dict(state_dict), settings, yaml_generator_module)

        message = result.errors[0].message
        assert "test_node" in message
        assert "on_error" in message
        assert "test_node" in _check(result, "blob_inline_refs").detail
        assert result.errors[0].suggestion


class TestEdgeContractSourceAndStructuralProducerRemedies:
    """elspeth-d39ec0c4d9 + elspeth-9f21f3c57d: source producers get the
    concrete guaranteed_fields repair, plugin-free gate/coalesce producers get
    the originates-upstream arm, and diagnostics speak composer ids."""

    @staticmethod
    def _edge_error(
        *,
        from_node_id: str,
        to_node_id: str,
        missing_fields: tuple[str, ...],
        from_component_type: str | None,
        component_type: str = "transform",
    ) -> EdgeContractError:
        return EdgeContractError(
            f"Edge from '{from_node_id}' to '{to_node_id}' invalid",
            from_node_id=from_node_id,
            to_node_id=to_node_id,
            producer_schema_name="(dynamic)",
            consumer_schema_name="(dynamic)",
            compatibility_result=CompatibilityResult(compatible=False, missing_fields=missing_fields),
            component_type=component_type,
            from_component_type=from_component_type,
        )

    def test_source_producer_leads_with_concrete_guarantee_repair_on_build_path(self) -> None:
        """graph=None (the BUILD path — where this family actually fires):
        the remedy must key on from_component_type, never on graph resolution."""
        exc = self._edge_error(
            from_node_id="source_csv_a1b2c3",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="source",
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(),
            outputs=(_make_output(name="results"),),
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=None)

        assert "patch_source_options(patch={'schema': {'mode': 'observed', 'guaranteed_fields': ['colour']}})" in suggestion
        assert "COMPLETE claim" in suggestion
        # Consumer relaxation stays available as the alternative.
        assert "relax the consumer" in suggestion.lower()
        # The old generic menu (patch the producer's plugin schema) is gone —
        # an observed source has no plugin output contract to mis-declare.
        assert "plugin output schemas are largely baked-in" not in suggestion

    def test_plugin_free_gate_producer_points_at_the_upstream_source(self) -> None:
        """Session 2e0c8ea3's shape: producer is a plugin-free config gate and
        both generic options were wrong (comment 8071 on elspeth-71617f1d21)."""
        exc = self._edge_error(
            from_node_id="config_gate_fan_out_5176d9a61403",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="gate",
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(),
            outputs=(_make_output(name="results"),),
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=None)

        assert "structural gate" in suggestion
        assert "no plugin" in suggestion
        assert "originates at the true producer" in suggestion
        assert "patch_source_options(patch={'schema': {'mode': 'observed', 'guaranteed_fields': ['colour']}})" in suggestion
        assert "COMPLETE claim" in suggestion

    def test_plugin_free_coalesce_producer_gets_the_same_arm(self) -> None:
        exc = self._edge_error(
            from_node_id="coalesce_merge_branches_a1b2c3",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="coalesce",
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(),
            outputs=(_make_output(name="results"),),
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=None)

        assert "structural coalesce" in suggestion
        assert "patch_source_options(" in suggestion

    def test_message_prints_composer_ids_and_aliases_compiled_ids(self) -> None:
        """With a graph, the headline speaks composer ids; the compiled DAG
        ids move to a detail line — ALIASED, never truncated."""
        exc = self._edge_error(
            from_node_id="source_csv_a1b2c3",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="source",
        )
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(
                NodeSpec(
                    id="classify",
                    node_type="transform",
                    plugin="llm",
                    input="classify",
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
            outputs=(_make_output(name="results"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_a1b2c3",),
            node_configs={"source_csv_a1b2c3": {"source_name": "source"}},
            transform_id_map={0: "transform_classify_d4e5f6"},
            transform_name_id_map={"classify": "transform_classify_d4e5f6"},
            sink_id_map={"results": "sink_results_f7g8h9"},
        )

        message, _suggestion = _format_edge_contract_failure(exc, state=state, graph=graph)

        assert "producer node 'source'" in message
        assert "consumer node 'classify'" in message
        assert "Compiled DAG node ids: producer 'source_csv_a1b2c3', consumer 'transform_classify_d4e5f6'." in message

    def test_message_keeps_compiled_ids_verbatim_on_the_build_path(self) -> None:
        """No graph, no map: the headline keeps the compiled ids IN PLACE and
        no compiled-detail line is fabricated."""
        exc = self._edge_error(
            from_node_id="source_csv_a1b2c3",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="source",
        )

        message, _suggestion = _format_edge_contract_failure(exc)

        assert "producer node 'source_csv_a1b2c3'" in message
        assert "consumer node 'transform_classify_d4e5f6'" in message
        assert "Compiled DAG node ids" not in message

    def test_transform_attribution_is_name_keyed_not_positional(self) -> None:
        """Two transforms whose STATE order disagrees with the graph's
        sequence order: attribution must follow the name map (the positional
        zip mis-attributed silently)."""
        first = NodeSpec(
            id="alpha",
            node_type="transform",
            plugin="field_mapper",
            input="alpha",
            on_success="beta",
            on_error="discard",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        second = NodeSpec(
            id="beta",
            node_type="transform",
            plugin="field_mapper",
            input="beta",
            on_success="results",
            on_error="discard",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        # State lists beta FIRST — a positional zip would hand beta's id to
        # the sequence-0 DAG node, which is alpha's.
        state = _make_state(
            source_options={"schema": {"mode": "observed"}},
            nodes=(second, first),
            outputs=(_make_output(name="results"),),
        )
        graph = _EdgeSuggestionGraph(
            sources=("source_csv_z9y8x7",),
            node_configs={"source_csv_z9y8x7": {"source_name": "source"}},
            transform_id_map={0: "transform_alpha_a1b2c3", 1: "transform_beta_d4e5f6"},
            transform_name_id_map={
                "alpha": "transform_alpha_a1b2c3",
                "beta": "transform_beta_d4e5f6",
            },
            sink_id_map={"results": "sink_results_f7g8h9"},
        )
        exc = self._edge_error(
            from_node_id="transform_alpha_a1b2c3",
            to_node_id="transform_beta_d4e5f6",
            missing_fields=("colour",),
            from_component_type="transform",
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=graph)

        assert "patch_node_options(node_id='beta'" in suggestion
        assert "patch_node_options(node_id='alpha'" in suggestion
        assert "patch_node_options(node_id='transform_" not in suggestion

    def test_plugin_free_gate_arm_with_multiple_sources_instructs_the_lookup(self) -> None:
        """Multi-source ambiguity: an UNNAMED patch_source_options call is
        ambiguous (or rejected) on a multi-source pipeline, so the arm must
        instruct identifying the feeding source instead of rendering one."""
        exc = self._edge_error(
            from_node_id="config_gate_fan_out_5176d9a61403",
            to_node_id="transform_classify_d4e5f6",
            missing_fields=("colour",),
            from_component_type="gate",
        )
        orders = _make_source({"schema": {"mode": "observed"}})
        refunds = SourceSpec(
            plugin="csv",
            on_success="classify",
            options={"schema": {"mode": "observed"}},
            on_validation_failure="discard",
        )
        state = CompositionState(
            sources={"orders": orders, "refunds": refunds},
            nodes=(),
            edges=(),
            outputs=(_make_output(name="results"),),
            metadata=PipelineMetadata(),
            version=1,
        )

        suggestion = _build_edge_contract_suggestion(exc, state=state, graph=None)

        assert "more than one source" in suggestion
        assert "get_pipeline_state(component='all')" in suggestion
        assert "patch_source_options(source_name=<the source feeding this path>" in suggestion
        # No unnamed executable call is offered.
        assert "patch_source_options(patch=" not in suggestion
        assert "COMPLETE claim" in suggestion


class TestValidatePipelineRemovedChromaPlugins:
    """A saved session naming a plugin removed in 0.8.18 is refused, not crashed.

    ``chroma_sink`` and ``rag_retrieval`` left with the chromadb dependency. A
    composition persisted before the upgrade still names them. Each one is
    poisoned onto the green base of ``TestValidatePipelineStateShapeMaterialization``
    (whose control test proves the base validates), and the real YAML generator
    and validation pipeline must return a blocked result attributed to it.
    """

    @pytest.fixture
    def state_dict_and_settings(self, tmp_path: Path) -> tuple[dict[str, Any], WebSettings]:
        blob_dir = tmp_path / "blobs" / "test-session"
        blob_dir.mkdir(parents=True)
        source_csv = blob_dir / "in.csv"
        source_csv.write_text("a,b\n1,2\n")
        return TestValidatePipelineStateShapeMaterialization._base_state_dict(str(source_csv)), _make_settings(data_dir=str(tmp_path))

    @staticmethod
    def _poison(state_dict: dict[str, Any], plugin: str) -> None:
        if plugin == "rag_retrieval":
            node = state_dict["nodes"][0]
            node["plugin"] = "rag_retrieval"
            node["options"] = {
                "output_prefix": "kb",
                "query_field": "a",
                "provider": "chroma",
                "provider_config": {"collection": "docs", "mode": "ephemeral"},
                "schema": {"mode": "observed"},
            }
        else:
            output = state_dict["outputs"][0]
            output["plugin"] = "chroma_sink"
            output["options"] = {
                "collection": "docs",
                "mode": "ephemeral",
                "field_mapping": {"document_field": "a", "id_field": "b", "metadata_fields": []},
                "schema": {"mode": "observed"},
            }

    @pytest.mark.parametrize("plugin", ["rag_retrieval", "chroma_sink"])
    @pytest.mark.parametrize("principal", ["web", "trained_operator"])
    def test_removed_plugin_blocks_validation_with_an_attributed_error(
        self,
        state_dict_and_settings: tuple[dict[str, Any], WebSettings],
        plugin: str,
        principal: str,
    ) -> None:
        state_dict, settings = state_dict_and_settings
        self._poison(state_dict, plugin)
        state = CompositionState.from_dict(state_dict)

        validate = validate_pipeline_for_web_principal if principal == "web" else validate_pipeline_for_trained_operator
        result = validate(state, settings, yaml_generator_module)

        assert result.is_valid is False
        messages = [error.message for error in result.errors]
        assert any(plugin in message for message in messages), messages


class TestWebScrapeUnsupportedSelectorValidation:
    """#88: a CSS selector soupsieve parses but cannot match is a validation error, not a crash.

    Runs the real composer YAML generator, settings load and plugin
    instantiation under a web principal; before the fix, soupsieve's
    NotImplementedError escaped validate_pipeline (the route then answers 500).
    """

    @staticmethod
    def _state(tmp_path: Path, next_link_selector: str) -> CompositionState:
        # Source paths must resolve under data_dir/blobs/<session> to pass path_allowlist.
        blobs_dir = tmp_path / "blobs" / "test-session"
        blobs_dir.mkdir(parents=True)
        text_path = blobs_dir / "urls.txt"
        text_path.write_text("https://example.com/\n", encoding="utf-8")
        return CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="scrape_in",
                options={"path": str(text_path), "column": "url", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="scrape",
                    node_type="transform",
                    plugin="web_scrape",
                    input="scrape_in",
                    on_success="main",
                    on_error="discard",
                    options={
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "fingerprint",
                        "format": "text",
                        "pagination": {"mode": "next_link_css", "next_link_selector": next_link_selector},
                        "http": {
                            "abuse_contact": "ops@somecompany.gov.au",
                            "scraping_reason": "User-authorised public web fetch",
                            "allowed_origins": ["https://example.com"],
                        },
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
                    name="main",
                    plugin="json",
                    options={"path": "outputs/out.json", "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

    @staticmethod
    def _validate(state: CompositionState, tmp_path: Path) -> ValidationResult:
        from types import SimpleNamespace

        from elspeth.web.composer import yaml_generator as composer_yaml_generator

        return validate_pipeline_for_web_principal(state, SimpleNamespace(data_dir=tmp_path), composer_yaml_generator)

    def test_supported_selector_reaches_plugin_instantiation(self, tmp_path: Path) -> None:
        """Control: the same pipeline with a supported selector instantiates its plugins."""
        result = self._validate(self._state(tmp_path, "a.next"), tmp_path)

        assert _check(result, "plugin_instantiation").passed is True, _check(result, "plugin_instantiation").detail

    @pytest.mark.parametrize("selector", ["a::before", "@page"])
    def test_unsupported_selector_is_a_plugin_instantiation_error(self, tmp_path: Path, selector: str) -> None:
        result = self._validate(self._state(tmp_path, selector), tmp_path)

        assert result.is_valid is False
        assert _check(result, "plugin_instantiation").passed is False
        assert any("next_link_selector is an unsupported CSS selector" in error.message for error in result.errors), [
            error.message for error in result.errors
        ]
