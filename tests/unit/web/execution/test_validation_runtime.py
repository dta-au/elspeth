"""Direct tests for runtime-admission validation phases C19-C24."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any, Never, cast
from unittest.mock import ANY, MagicMock, create_autospec

import pytest
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import ArgumentError

from elspeth.config_loading import load_settings_from_config_dict
from elspeth.contracts.data import CompatibilityResult
from elspeth.contracts.database_url import InvalidDatabaseURL, parse_database_url
from elspeth.contracts.errors import FrameworkBugError, SinkEffectCapabilityError
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    NamedListEntry,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretInventoryItem,
    SecretScope,
    WebSecretResolver,
)
from elspeth.contracts.security import SecretFingerprintError
from elspeth.core.config import ElspethSettings, load_bounded_pipeline_yaml
from elspeth.core.dag.graph import ExecutionGraph
from elspeth.core.dag.models import EdgeContractError, GraphValidationError, GraphValidationWarning
from elspeth.core.secrets import resolve_secret_refs
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.engine.orchestrator.preflight import assemble_and_validate_pipeline_config
from elspeth.engine.orchestrator.types import RouteValidationError
from elspeth.engine.orchestrator.value_source_validation import ValueSourceFinding, ValueSourceValidationError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import PluginNotFoundError
from elspeth.plugins.infrastructure.runtime_factory import PluginBundle, PluginPlacementError
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.execution._rendered_pipeline_yaml import RenderedPipelineYaml
from elspeth.web.execution._validation_diagnostics import (
    _EdgePatchTarget,
    _GateFanOutFinding,
    _IdentityFinding,
    _StaticLLMPromptFinding,
)
from elspeth.web.execution._validation_model import (
    AuthoredValidatedState,
    GraphedRuntime,
    InstantiatedRuntime,
    LoadedRuntime,
    MaterializedYaml,
    PhaseFailure,
    PhaseReport,
    PolicyLoweredState,
)
from elspeth.web.execution._validation_runtime import (
    build_gate_fan_out_advisory_checks,
    build_identity_advisory_checks,
    build_static_llm_prompt_advisory_checks,
    load_runtime_settings,
    validate_graph_structure,
    validate_route_targets,
    validate_runtime_plugins,
    validate_schema_compatibility,
    validate_value_source_compliance,
)
from elspeth.web.execution.preflight import build_runtime_graph, build_validated_runtime_graph, instantiate_runtime_plugins
from elspeth.web.execution.schemas import (
    SemanticEdgeContractResponse,
    ValidationError,
    ValidationWarning,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from tests.helpers.secret_audit import recorded_secret_accesses


@pytest.fixture(autouse=True)
def _record_runtime_secret_accesses(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    implementation = load_runtime_settings
    with recorded_secret_accesses() as recorder:

        def audited(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("secret_recorder", recorder)
            return implementation(*args, **kwargs)

        monkeypatch.setitem(globals(), "load_runtime_settings", audited)
        yield


def _state(*, version: int = 1) -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=version,
    )


def _contract() -> SemanticEdgeContractResponse:
    return SemanticEdgeContractResponse(
        from_id="source",
        to_id="sink",
        consumer_plugin="json",
        producer_plugin="csv",
        producer_field="value",
        consumer_field="value",
        outcome="satisfied",
        requirement_code="field.required",
    )


def _materialized(
    *,
    policy_state: CompositionState | None = None,
    materialized_state: CompositionState | None = None,
    pipeline_yaml: str = "sources: {}\nsinks: {}\n",
) -> MaterializedYaml:
    policy_state = policy_state or _state()
    return MaterializedYaml(
        authored=AuthoredValidatedState(
            policy=PolicyLoweredState(
                authored_state=policy_state,
                state=policy_state,
                operator_profile_secret_references=(),
                profiled_s3_audit_identities=(),
                profiled_textract_audit_identities=(),
                operator_resolved_model_node_ids=frozenset(),
            ),
            all_secret_refs=(),
            admitted_secret_sites=AdmittedSecretSites(()),
            semantic_contracts=(_contract(),),
        ),
        materialized_state=materialized_state or policy_state,
        pipeline=RenderedPipelineYaml.of_text(pipeline_yaml),
    )


def _loaded(materialized: MaterializedYaml | None = None) -> LoadedRuntime:
    return LoadedRuntime(materialized=materialized or _materialized(), settings=_settings())


def _settings() -> ElspethSettings:
    return cast(ElspethSettings, create_autospec(ElspethSettings, instance=True))


def _bundle() -> PluginBundle:
    return cast(PluginBundle, create_autospec(PluginBundle, instance=True))


def _instantiated(loaded: LoadedRuntime | None = None) -> InstantiatedRuntime:
    return InstantiatedRuntime(loaded=loaded or _loaded(), bundle=_bundle())


def _autospec_callable(target: object, **configuration: Any) -> MagicMock:
    return cast(MagicMock, create_autospec(target, **configuration))


def _graph(*, warnings: tuple[GraphValidationWarning, ...] = ()) -> MagicMock:
    graph = cast(MagicMock, create_autospec(ExecutionGraph, instance=True))
    graph.validation_warnings = warnings
    return graph


def _unexpected_edge_target(
    dag_node_id: str,
    *,
    state: CompositionState | None,
    graph: ExecutionGraph | None,
    component_type: str | None,
) -> Never:
    del dag_node_id, state, graph, component_type
    raise AssertionError("edge target resolver must not be called")


def _identity_edge_target(
    dag_node_id: str,
    *,
    state: CompositionState | None,
    graph: ExecutionGraph | None,
    component_type: str | None,
) -> _EdgePatchTarget:
    """Resolver double for arms where translation applies but no map exists."""
    del state, graph
    return _EdgePatchTarget(
        component_id=dag_node_id,
        component_type=component_type,
        display_name=f"{component_type or 'node'} '{dag_node_id}'",
        schema_patch_tool_call="patch_node_options()",
    )


def _unexpected_edge_formatter(
    exc: EdgeContractError,
    *,
    state: CompositionState | None,
    graph: ExecutionGraph | None,
) -> tuple[str, str]:
    del exc, state, graph
    raise AssertionError("edge formatter must not be called")


def _graphed(graph: ExecutionGraph | None = None) -> GraphedRuntime:
    return GraphedRuntime(instantiated=_instantiated(), graph=graph or _graph(), graph_warnings=())


def _snapshot(*available: PluginId) -> PluginAvailabilitySnapshot:
    return PluginAvailabilitySnapshot.create(
        policy_hash="runtime-phase-test",
        principal_scope="local:test",
        available=frozenset(available),
        unavailable=(),
        selected=(),
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="runtime-phase-test-generation",
    )


def _warning(
    warning: GraphValidationWarning,
    *,
    state: CompositionState | None = None,
    graph: ExecutionGraph | None = None,
) -> ValidationWarning:
    del state, graph
    return ValidationWarning(
        component_id=warning.node_ids[0] if warning.node_ids else None,
        component_type="graph",
        message=warning.message,
        suggestion=None,
        warning_code=warning.code,
    )


def _reframe_missing(exc: PydanticValidationError) -> list[ValidationError]:
    del exc
    return [
        ValidationError(
            component_id=None,
            component_type=None,
            message="Add a data source.",
            suggestion="Pick a source.",
            error_code="missing_source",
        )
    ]


def test_settings_phase_loads_exact_yaml_without_host_expansion_and_detaches_evidence() -> None:
    materialized = _materialized(pipeline_yaml="sources: {}\nsinks: {}\n")
    parsed_settings = _settings()
    load_settings_dict = _autospec_callable(load_settings_from_config_dict, return_value=parsed_settings)

    result = load_runtime_settings(
        materialized,
        operator_settings=None,
        secret_service=None,
        user_id=None,
        load_settings_dict=load_settings_dict,
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )
    assert isinstance(result, PhaseReport)
    materialized.authored.semantic_contracts[0].outcome = "conflict"

    assert result.artifact.settings is parsed_settings
    assert result.artifact.materialized is not materialized
    assert result.artifact.materialized.authored.policy is materialized.authored.policy
    assert result.artifact.materialized.materialized_state is materialized.materialized_state
    assert result.artifact.materialized.authored.semantic_contracts[0].outcome == "satisfied"
    assert [(check.name, check.detail) for check in result.checks] == [("settings_load", "Settings loaded successfully")]
    # The one bounded load of the exact text feeds the settings load; the
    # text is not parsed a second time through a YAML-string settings loader.
    load_settings_dict.assert_called_once_with({"sources": {}, "sinks": {}}, expand_env_vars=False)


def test_settings_phase_reframes_missing_parts_but_retains_raw_check_detail() -> None:
    class _RequiredParts(BaseModel):
        sources: dict[str, object]
        sinks: dict[str, object]

    with pytest.raises(PydanticValidationError) as exc_info:
        _RequiredParts.model_validate({})

    result = load_runtime_settings(
        _materialized(),
        operator_settings=None,
        secret_service=None,
        user_id=None,
        load_settings_dict=_autospec_callable(load_settings_from_config_dict, side_effect=exc_info.value),
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )

    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "settings_load"
    assert "Field required" in result.failed_check.detail
    assert [error.error_code for error in result.errors] == ["missing_source"]
    assert result.readiness.blockers[0].code == "incomplete_pipeline"
    assert result.semantic_contracts[0].outcome == "satisfied"


@pytest.mark.parametrize("error", [ValueError("invalid settings"), TypeError("wrong settings type")])
def test_settings_phase_converts_only_expected_non_pydantic_errors(error: Exception) -> None:
    result = load_runtime_settings(
        _materialized(),
        operator_settings=None,
        secret_service=None,
        user_id=None,
        load_settings_dict=_autospec_callable(load_settings_from_config_dict, side_effect=error),
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )

    assert isinstance(result, PhaseFailure)
    assert result.failed_check.detail == str(error)
    assert result.errors[0].message == str(error)
    assert result.readiness.blockers[0].code == "settings_load"


def test_settings_phase_propagates_unexpected_exceptions() -> None:
    with pytest.raises(RuntimeError, match="loader invariant"):
        load_runtime_settings(
            _materialized(),
            operator_settings=None,
            secret_service=None,
            user_id=None,
            load_settings_dict=_autospec_callable(load_settings_from_config_dict, side_effect=RuntimeError("loader invariant")),
            reframe_missing_parts=_reframe_missing,
            secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
        )


@pytest.mark.parametrize(
    "invocation",
    [
        "run_mode: replay",
        "run_mode: verify",
        "run_mode: LIVE",
        "run_mode: null",
        "run_mode: false",
        "replay_from: old-run",
        "run_mode: live\nreplay_from: old-run",
        "replay_from: ''",
        "replay_from: false",
    ],
)
@pytest.mark.parametrize("secret_resolver_present", [False, True])
def test_private_validation_refuses_nonlive_before_secret_access(
    invocation: str, secret_resolver_present: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elspeth.web.execution import _validation_runtime

    def forbid_secrets(*args: object, **kwargs: object) -> Never:
        raise AssertionError("nonlive Web validation reached secret processing")

    monkeypatch.setattr(_validation_runtime, "resolve_secret_refs", forbid_secrets)
    monkeypatch.setattr(_validation_runtime, "redact_secret_refs_for_validation", forbid_secrets)
    materialized = _materialized(pipeline_yaml=f"{invocation}\nsources: {{}}\nsinks: {{}}\nprivate: {{secret_ref: FLOW_URL}}\n")
    sites = AdmittedSecretSites((AdmittedSecretSite(("private",), "FLOW_URL", None, "marker", "authored"),))
    materialized = replace(
        materialized, authored=replace(materialized.authored, all_secret_refs=(("FLOW_URL", None),), admitted_secret_sites=sites)
    )
    load_settings_dict = _autospec_callable(load_settings_from_config_dict)
    result = load_runtime_settings(
        materialized,
        operator_settings=None,
        secret_service=cast(WebSecretResolver, create_autospec(WebSecretResolver, instance=True, spec_set=True))
        if secret_resolver_present
        else None,
        user_id="test",
        load_settings_dict=load_settings_dict,
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )
    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "settings_load"
    assert result.failed_check.detail == "Web execution does not support nonlive run invocation"
    load_settings_dict.assert_not_called()


@pytest.mark.parametrize("invocation", ["", "run_mode: live\n", "run_mode: live\nreplay_from: null\n"])
def test_private_validation_live_invocation_reaches_ordinary_secret_resolution(invocation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.execution import _validation_runtime

    materialized = _materialized(pipeline_yaml=f"{invocation}sources: {{}}\nsinks: {{}}\nprivate: {{secret_ref: FLOW_URL}}\n")
    sites = AdmittedSecretSites((AdmittedSecretSite(("private",), "FLOW_URL", None, "marker", "authored"),))
    materialized = replace(
        materialized, authored=replace(materialized.authored, all_secret_refs=(("FLOW_URL", None),), admitted_secret_sites=sites)
    )
    parsed_config = load_bounded_pipeline_yaml(materialized.pipeline.text)
    resolve = _autospec_callable(_validation_runtime.resolve_secret_refs, spec_set=True, return_value=(parsed_config, ()))
    monkeypatch.setattr(_validation_runtime, "resolve_secret_refs", resolve)
    parsed_settings = _settings()
    loader = _autospec_callable(load_settings_from_config_dict, return_value=parsed_settings)
    result = load_runtime_settings(
        materialized,
        operator_settings=None,
        secret_service=cast(WebSecretResolver, create_autospec(WebSecretResolver, instance=True, spec_set=True)),
        user_id="test",
        load_settings_dict=loader,
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )
    assert isinstance(result, PhaseReport)
    assert result.artifact.settings is parsed_settings
    resolve.assert_called_once()
    loader.assert_called_once_with(parsed_config, expand_env_vars=False)


def test_plugin_and_value_source_successes_are_separate_ordered_phases() -> None:
    loaded = _loaded()
    bundle = _bundle()
    instantiate = _autospec_callable(instantiate_runtime_plugins, return_value=bundle)

    plugins = validate_runtime_plugins(
        loaded,
        plugin_snapshot=_snapshot(),
        instantiate_plugins=instantiate,
    )
    assert isinstance(plugins, PhaseReport)
    values = validate_value_source_compliance(plugins.artifact)
    assert isinstance(values, PhaseReport)

    assert [check.name for check in plugins.checks] == ["plugin_instantiation"]
    assert [check.name for check in values.checks] == ["value_source_compliance"]
    assert values.artifact is not plugins.artifact
    assert values.artifact.bundle is bundle
    assert values.artifact.loaded.settings is loaded.settings
    instantiate.assert_called_once_with(loaded.settings, plugin_snapshot=ANY)


def test_value_source_failure_records_plugin_pass_and_attributed_errors() -> None:
    finding = ValueSourceFinding(component_id="llm_1", field_name="model", reason="not in catalog")
    error = ValueSourceValidationError("bad model", findings=(finding,))

    result = validate_runtime_plugins(
        _loaded(),
        plugin_snapshot=_snapshot(),
        instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=error),
    )

    assert isinstance(result, PhaseFailure)
    assert [check.name for check in result.passed_checks] == ["plugin_instantiation"]
    assert result.failed_check.name == "value_source_compliance"
    assert result.errors[0].component_id == "llm_1"
    assert result.errors[0].component_type == "transform"
    assert result.readiness.blockers[0].code == "value_source_compliance"


@pytest.mark.parametrize(
    ("error", "component_type"),
    [
        (PluginNotFoundError("missing plugin"), None),
        (
            PluginConfigError(
                "Invalid configuration for CSVSourceConfig",
                cause="path missing",
                plugin_class="CSVSourceConfig",
                plugin_name="csv",
                component_type="source",
            ),
            "source",
        ),
        (FileExistsError("Output path already exists"), "sink"),
    ],
)
def test_plugin_phase_discriminates_expected_construction_failures(error: Exception, component_type: str | None) -> None:
    result = validate_runtime_plugins(
        _loaded(),
        plugin_snapshot=_snapshot(),
        instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=error),
    )

    assert isinstance(result, PhaseFailure)
    assert result.passed_checks == ()
    assert result.failed_check.name == "plugin_instantiation"
    assert result.errors[0].component_type == component_type
    assert result.readiness.blockers[0].code == "plugin_instantiation"
    if isinstance(error, PluginConfigError):
        assert result.failed_check.detail == "Invalid configuration for source 'csv': path missing"
    if isinstance(error, FileExistsError):
        assert result.errors[0].suggestion is not None
        assert "collision_policy='auto_increment'" in result.errors[0].suggestion


@pytest.mark.usefixtures("clean_provider_environment")
@pytest.mark.parametrize(
    ("variable", "value", "guidance"),
    [("OPENAI_ORG_ID", "ExampleValueé", "ASCII"), ("AZURE_OPENAI_AD_TOKEN", "ExampleValue", "Unset")],
)
def test_plugin_phase_reports_provider_environment_configuration(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, guidance: str
) -> None:
    config = {
        "provider": "azure",
        "deployment_name": "gpt-4o-mini",
        "endpoint": "https://example.openai.azure.com",
        "api_key": "ConfiguredExample",
        "prompt_template": "Summarise the audit topic.",
        "schema": {"mode": "observed"},
        "on_validation_failure": "discard",
    }
    settings = load_settings_from_config_dict(
        {
            "sources": {"briefing": {"plugin": "llm", "options": config, "on_success": "output"}},
            "sinks": {
                "output": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {"path": "report.json", "schema": {"mode": "observed"}},
                }
            },
        }
    )
    monkeypatch.setenv(variable, value)
    result = validate_runtime_plugins(
        LoadedRuntime(materialized=_materialized(), settings=settings),
        plugin_snapshot=_snapshot(PluginId("source", "llm"), PluginId("sink", "json")),
        instantiate_plugins=instantiate_runtime_plugins,
    )
    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == result.readiness.blockers[0].code == "plugin_instantiation"
    (error,) = result.errors
    assert (error.component_type, error.component_id) == ("source", "llm")
    assert variable in error.message and guidance in error.message
    assert "ConfiguredExample" not in repr(result) and "ExampleValue" not in repr(result)


def test_plugin_phase_propagates_unexpected_exceptions() -> None:
    with pytest.raises(RuntimeError, match="plugin invariant"):
        validate_runtime_plugins(
            _loaded(),
            plugin_snapshot=_snapshot(),
            instantiate_plugins=_autospec_callable(
                instantiate_runtime_plugins,
                side_effect=RuntimeError("plugin invariant"),
            ),
        )


@pytest.mark.parametrize(
    "error",
    [
        SinkEffectCapabilityError("DUMMYPASSWORDMARKER unavailable dialect"),
        ArgumentError("postgresql://u:DUMMYPASSWORDMARKER@h/db?x"),  # secret-scan: allow-this-line
        SecretFingerprintError("DUMMYPASSWORDMARKER"),
    ],
)
def test_plugin_phase_input_errors_are_typed_and_scrubbed(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    result = validate_runtime_plugins(
        _loaded(),
        plugin_snapshot=_snapshot(),
        instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=error),
    )
    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "plugin_instantiation"
    assert result.errors[0].error_code == "runtime_plugin_instantiation_failed"
    assert result.errors[0].message == "A configured step could not be constructed during runtime validation."
    assert "DUMMYPASSWORDMARKER" not in repr(result)
    assert "DUMMYPASSWORDMARKER" not in caplog.text


def test_plugin_phase_reports_database_url_category(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(InvalidDatabaseURL) as caught:
        parse_database_url("postgresql://RoleZ9:PhaseNeedleZ9@HostZ9:PhaseNeedleZ9/StoreZ9")  # secret-scan: allow-this-line
    result = validate_runtime_plugins(
        _loaded(),
        plugin_snapshot=_snapshot(),
        instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=caught.value),
    )
    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "plugin_instantiation"
    assert result.errors[0].error_code == "runtime_plugin_instantiation_failed"
    assert result.errors[0].message == result.failed_check.detail
    assert "bad_port" in result.errors[0].message
    for fragment in ("postgresql", "RoleZ9", "PhaseNeedleZ9", "HostZ9", "StoreZ9"):
        assert fragment not in repr(result)
        assert fragment not in caplog.text


def test_csv_output_config_error_points_to_the_setting_to_change() -> None:
    def settings(header: str) -> ElspethSettings:
        return load_settings_from_config_dict(
            {
                "sources": {
                    "rows": {
                        "plugin": "csv",
                        "on_success": "report",
                        "options": {
                            "path": "in.csv",
                            "schema": {"mode": "observed"},
                            "on_validation_failure": "discard",
                        },
                    }
                },
                "sinks": {
                    "report": {
                        "plugin": "csv",
                        "on_write_failure": "discard",
                        "options": {
                            "path": "report.csv",
                            "schema": {"mode": "observed"},
                            "headers": {"id": header},
                        },
                    }
                },
            }
        )

    snapshot = _snapshot(PluginId("source", "csv"), PluginId("sink", "csv"))

    def preview(header: str) -> PhaseFailure | PhaseReport[InstantiatedRuntime]:
        return validate_runtime_plugins(
            LoadedRuntime(materialized=_materialized(), settings=settings(header)),
            plugin_snapshot=snapshot,
            instantiate_plugins=instantiate_runtime_plugins,
        )

    result = preview("x__fallback")
    assert isinstance(result, PhaseFailure)
    (error,) = result.errors
    assert error.error_code is None
    assert (error.component_type, error.component_id) == ("sink", "report")
    assert result.readiness.blockers[0].component_id == "report"
    assert "report" in error.message and "Change headers['id']" in error.message and "x__fallback" in error.message
    with pytest.raises(PluginConfigError, match="Output 'report'"):
        build_validated_runtime_graph(settings("x__fallback"), plugin_snapshot=snapshot)
    assert isinstance(preview("ID"), PhaseReport)
    build_validated_runtime_graph(settings("ID"), plugin_snapshot=snapshot)


def test_plugin_phase_placement_refusal_preserves_authored_fix_and_node_attribution() -> None:
    error = PluginPlacementError(
        "Aggregation 'summary' requires a batch-aware transform.",
        component_id="summary",
        component_type="aggregation",
    )
    result = validate_runtime_plugins(
        _loaded(),
        plugin_snapshot=_snapshot(),
        instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=error),
    )

    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "plugin_instantiation"
    assert result.failed_check.detail == "A step is declared where its plugin cannot run."
    assert result.errors[0].error_code == "runtime_plugin_placement_invalid"
    assert result.errors[0].message == str(error)
    assert result.errors[0].component_id == "summary"
    assert result.errors[0].component_type == "aggregation"
    assert result.errors[0].suggestion is None
    assert result.readiness.blockers[0].code == "plugin_instantiation"
    assert result.readiness.blockers[0].detail == "A step is declared where its plugin cannot run."
    assert result.readiness.blockers[0].component_id == "summary"
    assert result.readiness.blockers[0].component_type == "aggregation"


def test_plugin_phase_contract_error_still_propagates() -> None:
    with pytest.raises(TypeError, match="nominal contract"):
        validate_runtime_plugins(
            _loaded(),
            plugin_snapshot=_snapshot(),
            instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=TypeError("nominal contract")),
        )


def test_plugin_phase_invariant_value_error_still_propagates() -> None:
    with pytest.raises(ValueError, match="factory invariant"):
        validate_runtime_plugins(
            _loaded(),
            plugin_snapshot=_snapshot(),
            instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=ValueError("factory invariant")),
        )


def test_plugin_phase_framework_bug_still_propagates() -> None:
    with pytest.raises(FrameworkBugError, match="factory invariant"):
        validate_runtime_plugins(
            _loaded(),
            plugin_snapshot=_snapshot(),
            instantiate_plugins=_autospec_callable(instantiate_runtime_plugins, side_effect=FrameworkBugError("factory invariant")),
        )


def test_graph_phase_preserves_warning_order_and_first_node_attribution() -> None:
    warning_a = GraphValidationWarning(code="A", message="first", node_ids=("node_a", "node_b"))
    warning_b = GraphValidationWarning(code="B", message="second", node_ids=())
    graph = _graph(warnings=(warning_a, warning_b))
    build_graph = _autospec_callable(build_runtime_graph, return_value=graph)
    instantiated = _instantiated()

    result = validate_graph_structure(
        instantiated,
        plugin_snapshot=_snapshot(),
        build_graph=build_graph,
        warning_to_validation_warning=_warning,
        edge_patch_target_for_node_id=_unexpected_edge_target,
        format_edge_contract_failure=_unexpected_edge_formatter,
    )
    assert isinstance(result, PhaseReport)

    assert result.artifact.graph is graph
    assert [warning.warning_code for warning in result.artifact.graph_warnings] == ["A", "B"]
    assert result.artifact.graph_warnings[0].component_id == "node_a"
    assert result.artifact.graph_warnings[0].message == "first"
    assert result.checks[0].detail == "Graph structure is valid with 2 warning(s)"
    assert result.checks[0].affected_nodes == ("node_a",)
    build_graph.assert_called_once_with(instantiated.loaded.settings, instantiated.bundle)
    graph.validate.assert_called_once_with()


def test_graph_phase_converts_graph_errors_and_propagates_unexpected_errors() -> None:
    graph_error = GraphValidationError("bad graph", component_id="gate_1", component_type="gate")
    failure = validate_graph_structure(
        _instantiated(),
        plugin_snapshot=_snapshot(),
        build_graph=_autospec_callable(build_runtime_graph, side_effect=graph_error),
        warning_to_validation_warning=_warning,
        # The plain graph-error arm now routes its component id through the
        # resolver (elspeth-9f21f3c57d); on the build path there is no graph,
        # so translation is the identity.
        edge_patch_target_for_node_id=_identity_edge_target,
        format_edge_contract_failure=_unexpected_edge_formatter,
    )
    assert isinstance(failure, PhaseFailure)
    assert failure.failed_check.name == "graph_structure"
    assert failure.errors[0].component_id == "gate_1"
    assert failure.readiness.blockers[0].code == "graph_structure"

    with pytest.raises(RuntimeError, match="graph invariant"):
        validate_graph_structure(
            _instantiated(),
            plugin_snapshot=_snapshot(),
            build_graph=_autospec_callable(build_runtime_graph, side_effect=RuntimeError("graph invariant")),
            warning_to_validation_warning=_warning,
            edge_patch_target_for_node_id=_unexpected_edge_target,
            format_edge_contract_failure=_unexpected_edge_formatter,
        )


def test_graph_phase_routes_build_raised_edge_contract_error_to_rich_diagnostics() -> None:
    """A build-raised EdgeContractError gets the phase-3 formatter treatment.

    The graph never exists when the build raises, so both diagnostic
    collaborators must receive the authored policy state and ``graph=None``
    (patch-target resolution degrades to the DAG node id downstream).
    """
    policy_state = _state()
    edge_error = EdgeContractError(
        "edge mismatch",
        from_node_id="producer",
        to_node_id="consumer",
        producer_schema_name="Producer",
        consumer_schema_name="Consumer",
        compatibility_result=CompatibilityResult(compatible=False, type_mismatches=(("score", "float", "str"),)),
        component_type="transform",
    )
    seen: list[tuple[CompositionState | None, ExecutionGraph | None]] = []

    def edge_target(
        dag_node_id: str,
        *,
        state: CompositionState | None,
        graph: ExecutionGraph | None,
        component_type: str | None,
    ) -> _EdgePatchTarget:
        del component_type
        assert dag_node_id == "consumer"
        seen.append((state, graph))
        return _EdgePatchTarget(
            component_id="consumer",
            component_type="transform",
            display_name="transform 'consumer'",
            schema_patch_tool_call="patch_node_options()",
        )

    def format_edge(
        exc: EdgeContractError,
        *,
        state: CompositionState | None,
        graph: ExecutionGraph | None,
    ) -> tuple[str, str]:
        del exc
        seen.append((state, graph))
        return "rich edge message", "rich edge suggestion"

    failure = validate_graph_structure(
        _instantiated(_loaded(_materialized(policy_state=policy_state, materialized_state=_state(version=2)))),
        plugin_snapshot=_snapshot(),
        build_graph=_autospec_callable(build_runtime_graph, side_effect=edge_error),
        warning_to_validation_warning=_warning,
        edge_patch_target_for_node_id=edge_target,
        format_edge_contract_failure=format_edge,
    )

    assert isinstance(failure, PhaseFailure)
    assert [(state is policy_state, graph) for state, graph in seen] == [(True, None), (True, None)]
    assert failure.failed_check.name == "graph_structure"
    assert failure.failed_check.detail == "edge mismatch"
    assert failure.errors[0].component_id == "consumer"
    assert failure.errors[0].message == "rich edge message"
    assert failure.errors[0].suggestion == "rich edge suggestion"
    assert failure.readiness.blockers[0].code == "graph_structure"


def test_route_phase_calls_runtime_validator_with_exact_admitted_artifacts() -> None:
    graphed = _graphed()
    validate_routes = _autospec_callable(assemble_and_validate_pipeline_config, return_value=object())

    result = validate_route_targets(graphed, validate_routes=validate_routes)
    assert isinstance(result, PhaseReport)
    assert result.artifact is not graphed
    assert result.artifact.graph is graphed.graph
    assert result.artifact.instantiated.bundle is graphed.instantiated.bundle
    validate_routes.assert_called_once_with(
        sources=graphed.instantiated.bundle.sources,
        transforms=graphed.instantiated.bundle.transforms,
        sinks=graphed.instantiated.bundle.sinks,
        aggregations=graphed.instantiated.bundle.aggregations,
        settings=graphed.instantiated.loaded.settings,
        graph=graphed.graph,
    )
    assert result.checks[0].name == "route_target_resolution"


def test_route_phase_catches_only_route_validation_error() -> None:
    failure = validate_route_targets(
        _graphed(),
        validate_routes=_autospec_callable(
            assemble_and_validate_pipeline_config,
            side_effect=RouteValidationError("missing sink"),
        ),
    )
    assert isinstance(failure, PhaseFailure)
    assert failure.failed_check.name == "route_target_resolution"
    assert failure.readiness.blockers[0].code == "route_target_resolution"

    with pytest.raises(RuntimeError, match="route invariant"):
        validate_route_targets(
            _graphed(),
            validate_routes=_autospec_callable(
                assemble_and_validate_pipeline_config,
                side_effect=RuntimeError("route invariant"),
            ),
        )


def test_schema_phase_uses_authored_policy_state_for_rich_edge_diagnostics() -> None:
    # Distinct by value, not just identity: version=2 makes an accidental
    # swap to the materialized state fail the equality assertions below.
    policy_state = _state()
    materialized_state = _state(version=2)
    graph = _graph()
    edge_error = EdgeContractError(
        "edge mismatch",
        from_node_id="producer",
        to_node_id="consumer",
        producer_schema_name="Producer",
        consumer_schema_name="Consumer",
        compatibility_result=CompatibilityResult(compatible=False, missing_fields=("value",)),
        component_type="transform",
    )
    graph.validate_edge_compatibility.side_effect = edge_error
    graphed = GraphedRuntime(
        instantiated=_instantiated(_loaded(_materialized(policy_state=policy_state, materialized_state=materialized_state))),
        graph=graph,
        graph_warnings=(),
    )
    seen: list[CompositionState] = []

    def edge_target(
        dag_node_id: str,
        *,
        state: CompositionState,
        graph: ExecutionGraph,
        component_type: str | None,
    ) -> _EdgePatchTarget:
        del dag_node_id, graph, component_type
        seen.append(state)
        return _EdgePatchTarget(
            component_id="composer_consumer",
            component_type="transform",
            display_name="composer consumer",
            schema_patch_tool_call="patch_node_options()",
        )

    def format_edge(exc: EdgeContractError, *, state: CompositionState, graph: ExecutionGraph) -> tuple[str, str]:
        del exc, graph
        seen.append(state)
        return "rich edge message", "rich edge suggestion"

    result = validate_schema_compatibility(
        graphed,
        edge_patch_target_for_node_id=edge_target,
        format_edge_contract_failure=format_edge,
    )

    assert isinstance(result, PhaseFailure)
    assert seen == [policy_state, policy_state]
    assert seen[0] is policy_state
    assert seen[1] is policy_state
    assert result.failed_check.detail == "edge mismatch"
    assert result.errors[0].component_id == "composer_consumer"
    assert result.errors[0].message == "rich edge message"
    assert result.errors[0].suggestion == "rich edge suggestion"


def test_schema_phase_plain_error_and_success_preserve_exact_graph() -> None:
    failing_graph = _graph()
    failing_graph.validate_edge_compatibility.side_effect = GraphValidationError(
        "schema mismatch",
        component_id="sink",
        component_type="sink",
    )
    failure = validate_schema_compatibility(
        _graphed(failing_graph),
        # The plain graph-error arm routes its component id through the
        # resolver now (elspeth-9f21f3c57d); this double keeps it identity.
        edge_patch_target_for_node_id=_identity_edge_target,
        format_edge_contract_failure=_unexpected_edge_formatter,
    )
    assert isinstance(failure, PhaseFailure)
    assert failure.errors[0].message == "schema mismatch"
    assert failure.errors[0].suggestion is None
    assert failure.errors[0].component_id == "sink"

    graph = _graph()
    graphed = _graphed(graph)
    success = validate_schema_compatibility(
        graphed,
        edge_patch_target_for_node_id=_unexpected_edge_target,
        format_edge_contract_failure=_unexpected_edge_formatter,
    )
    assert isinstance(success, PhaseReport)
    assert success.artifact is not graphed
    assert success.artifact.graph is graph
    assert success.checks[0].name == "schema_compatibility"


def test_identity_advisory_checks_use_policy_state_and_preserve_exact_prose() -> None:
    # materialized_state differs by value (version=2) so this test can tell
    # the two states apart; the identity assertion below then proves the
    # finder received the authored policy state, never the materialized one.
    policy_state = _state()
    graphed = GraphedRuntime(
        instantiated=_instantiated(_loaded(_materialized(policy_state=policy_state, materialized_state=_state(version=2)))),
        graph=_graph(),
        graph_warnings=(),
    )
    finding = _IdentityFinding(
        node_id="passthrough",
        upstream_id="producer",
        sink_name="primary",
        sink_schema_mode="observed",
    )
    seen: list[CompositionState] = []

    def finder(state: CompositionState) -> list[_IdentityFinding]:
        seen.append(state)
        return [finding]

    checks = build_identity_advisory_checks(graphed, find_identity_node_advisories=finder)

    assert seen == [policy_state]
    assert seen[0] is policy_state
    assert len(checks) == 1
    assert checks[0].name == "identity_node_advisory"
    assert checks[0].affected_nodes == ("passthrough",)
    assert "between 'producer' and sink 'primary', which uses schema.mode: observed" in checks[0].detail
    assert "Consider removing it" in checks[0].detail


def test_gate_fan_out_advisory_checks_use_policy_state_and_preserve_exact_prose() -> None:
    # Same authored-vs-materialized discrimination as the identity sibling:
    # value-distinct states plus an identity assertion, so a silent switch to
    # the masked materialized state fails here rather than nowhere.
    policy_state = _state()
    graphed = GraphedRuntime(
        instantiated=_instantiated(_loaded(_materialized(policy_state=policy_state, materialized_state=_state(version=2)))),
        graph=_graph(),
        graph_warnings=(),
    )
    finding = _GateFanOutFinding(node_id="fanout", condition="True", destinations=("archive", "primary"))
    seen: list[CompositionState] = []

    def finder(state: CompositionState) -> list[_GateFanOutFinding]:
        seen.append(state)
        return [finding]

    checks = build_gate_fan_out_advisory_checks(graphed, find_gate_fan_out_advisories=finder)

    assert seen == [policy_state]
    assert seen[0] is policy_state
    assert len(checks) == 1
    assert checks[0].name == "gate_fan_out_advisory"
    assert checks[0].affected_nodes == ("fanout",)
    assert "constant condition 'True'" in checks[0].detail
    assert "both of its routes deliver to the same destinations ('archive', 'primary')" in checks[0].detail


def test_static_llm_prompt_advisory_checks_use_policy_state_and_preserve_exact_prose() -> None:
    policy_state = _state()
    graphed = GraphedRuntime(
        instantiated=_instantiated(_loaded(_materialized(policy_state=policy_state, materialized_state=_state(version=2)))),
        graph=_graph(),
        graph_warnings=(),
    )
    finding = _StaticLLMPromptFinding(node_id="classify")
    seen: list[CompositionState] = []

    def finder(state: CompositionState) -> list[_StaticLLMPromptFinding]:
        seen.append(state)
        return [finding]

    checks = build_static_llm_prompt_advisory_checks(graphed, find_static_llm_prompt_advisories=finder)

    assert seen == [policy_state]
    assert seen[0] is policy_state
    assert len(checks) == 1
    assert checks[0].name == "static_llm_prompt_advisory"
    assert checks[0].affected_nodes == ("classify",)
    assert "has a prompt_template that interpolates no row" in checks[0].detail
    assert "use the 'llm' source (source:llm)" in checks[0].detail
    assert "emits one response row" in checks[0].detail


def test_runtime_carriers_snapshot_envelopes_but_preserve_executable_identities() -> None:
    materialized = _materialized()
    settings = _settings()
    loaded = LoadedRuntime(materialized=materialized, settings=settings)
    materialized.authored.semantic_contracts[0].outcome = "conflict"
    assert loaded.materialized is not materialized
    assert loaded.materialized.authored.semantic_contracts[0].outcome == "satisfied"
    assert loaded.settings is settings

    bundle = _bundle()
    instantiated = InstantiatedRuntime(loaded=loaded, bundle=bundle)
    loaded.materialized.authored.semantic_contracts[0].outcome = "conflict"
    assert instantiated.loaded is not loaded
    assert instantiated.loaded.materialized.authored.semantic_contracts[0].outcome == "satisfied"
    assert instantiated.loaded.settings is settings
    assert instantiated.bundle is bundle

    graph = _graph()
    warning = ValidationWarning(
        component_id="node",
        component_type="graph",
        message="original",
        suggestion=None,
        warning_code="WARN",
    )
    graphed = GraphedRuntime(instantiated=instantiated, graph=graph, graph_warnings=(warning,))
    instantiated.loaded.materialized.authored.semantic_contracts[0].outcome = "unknown"
    warning.message = "mutated"
    assert graphed.instantiated is not instantiated
    assert graphed.instantiated.loaded.materialized.authored.semantic_contracts[0].outcome == "satisfied"
    assert graphed.instantiated.loaded.settings is settings
    assert graphed.instantiated.bundle is bundle
    assert graphed.graph is graph
    assert graphed.graph_warnings[0].message == "original"


class _CanaryResolver:
    def __init__(self, value: str) -> None:
        self.value = value

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem("SINK_TOKEN", "user", True)]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name == "SINK_TOKEN"

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return ResolvedSecret("SINK_TOKEN", self.value, "user", "a" * 64) if name == "SINK_TOKEN" else None


# A rejected sink name puts the whole sinks mapping into the structured
# error. Keep the test value at the tail, where verbose rendering includes it.
_ECHO_PIPELINE = """\
sources:
  source:
    plugin: csv
    on_success: Out
    options: {on_validation_failure: discard}
sinks:
  Out:
    plugin: json
    on_write_failure: discard
    options: {token: {secret_ref: SINK_TOKEN}}
"""


class _VerboseSettings(ElspethSettings, hide_input_in_errors=False):
    """Exercise the web formatter independently of the settings display policy."""


def _load_verbose_settings(config_dict: Mapping[str, object], *, expand_env_vars: bool = False) -> ElspethSettings:
    assert not expand_env_vars
    return _VerboseSettings.model_validate(config_dict)


@pytest.mark.parametrize("verbose", [False, True], ids=["production", "verbose-control"])
def test_settings_failure_never_echoes_a_value_resolved_at_an_admitted_site(verbose: bool) -> None:
    from elspeth.web.execution._validation_diagnostics import _reframe_settings_missing_parts

    canary = "canary7f3a91c2"
    resolver = _CanaryResolver(canary)
    sites = AdmittedSecretSites((AdmittedSecretSite(("sinks", "Out", "options", "token"), "SINK_TOKEN", None, "marker", "authored"),))
    materialized = _materialized(pipeline_yaml=_ECHO_PIPELINE)
    materialized = replace(materialized, authored=replace(materialized.authored, admitted_secret_sites=sites))

    # Both failures must contain the resolved input. The production model hides
    # it in str(exc). The verbose control detects a formatter using str(exc).
    loader = _load_verbose_settings if verbose else load_settings_from_config_dict
    with recorded_secret_accesses() as recorder:
        resolved, _ = resolve_secret_refs(
            load_bounded_pipeline_yaml(_ECHO_PIPELINE),
            resolver,
            "user",
            sites=sites,
            recorder=recorder,
        )
    with pytest.raises(PydanticValidationError) as raw:
        loader(resolved, expand_env_vars=False)
    (sinks_error,) = (error for error in raw.value.errors() if error["loc"] == ("sinks",))
    assert sinks_error["input"]["Out"]["options"]["token"] == canary
    assert (canary in str(raw.value)) is verbose

    result = load_runtime_settings(
        materialized,
        operator_settings=None,
        secret_service=cast(WebSecretResolver, resolver),
        user_id="user",
        load_settings_dict=loader,
        reframe_missing_parts=_reframe_settings_missing_parts,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )

    assert isinstance(result, PhaseFailure)
    assert result.failed_check.name == "settings_load"
    assert "Out" in result.failed_check.detail
    assert [error.message for error in result.errors] == [result.failed_check.detail]
    rendered = [result.failed_check.detail, *(error.message for error in result.errors)]
    assert [text for text in rendered if canary in text] == []


class _ProfileResolver(ScopedSecretResolverContract):
    def __init__(self, value: str) -> None:
        self.value = value

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem("PROFILE_KEY", "server", True)]

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return name == "PROFILE_KEY" and scope == "server"

    def has_ref(self, user_id: str, name: str) -> bool:
        return name == "PROFILE_KEY"

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return ResolvedSecret("PROFILE_KEY", self.value, "server", "a" * 64) if name == "PROFILE_KEY" else None

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        return self.resolve(user_id, name)


_PROFILE_ONLY_PIPELINE = """\
sources: {}
transforms:
- name: classify
  options: {api_key: {secret_ref: PROFILE_KEY, secret_scope: server}}
gates:
- name: split
  condition: ${PROFILE_KEY}
  on_error: discard
  routes: {"true": {secret_ref: PROFILE_KEY, secret_scope: server}}
sinks: {}
"""


def test_a_profile_marker_alone_resolves_its_one_site_and_nothing_else() -> None:
    """The operator profile's credential is the only reference; its name written in a gate stays the text it is."""
    resolver = _ProfileResolver("canary0b1c2d3e")
    sites = AdmittedSecretSites(
        (
            AdmittedSecretSite(
                ("transforms", NamedListEntry("classify"), "options", "api_key"), "PROFILE_KEY", "server", "marker", "operator_profile"
            ),
        )
    )
    materialized = _materialized(pipeline_yaml=_PROFILE_ONLY_PIPELINE)
    materialized = replace(materialized, authored=replace(materialized.authored, admitted_secret_sites=sites))
    loader = _autospec_callable(load_settings_from_config_dict, return_value=_settings())

    result = load_runtime_settings(
        materialized,
        operator_settings=None,
        secret_service=resolver,
        user_id="user",
        load_settings_dict=loader,
        reframe_missing_parts=_reframe_missing,
        secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
    )

    assert isinstance(result, PhaseReport)
    loaded = loader.call_args.args[0]
    assert loaded["transforms"][0]["options"]["api_key"] == "canary0b1c2d3e"
    assert loaded["gates"] == [
        {
            "name": "split",
            "condition": "${PROFILE_KEY}",
            "on_error": "discard",
            "routes": {"true": {"secret_ref": "PROFILE_KEY", "secret_scope": "server"}},
        }
    ]
