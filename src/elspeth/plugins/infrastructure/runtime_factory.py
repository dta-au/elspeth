"""Runtime plugin construction helpers.

This module is L3-neutral plugin infrastructure: CLI and web entry points can
use it to build plugin instances, while L2 engine code continues to consume
already-instantiated primitives.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from elspeth.contracts import SinkProtocol, SourceProtocol, TransformProtocol
from elspeth.contracts.enums import OutputMode, RunMode
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import (
    AuditExportFormat,
    ResolvedSinkEffectMode,
    SinkEffectExecutionPurpose,
    SinkEffectRuntimeBinding,
)
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.engine.orchestrator.preflight import (
    validate_audit_export_sink_type_capability,
    validate_sink_effect_type_capability,
)
from elspeth.plugins.infrastructure.config_base import PluginConfigError

if TYPE_CHECKING:
    from elspeth.core.config import (
        AggregationSettings,
        CollectorSettings,
        ElspethSettings,
        LandscapeExportSettings,
        SourceSettings,
        TransformSettings,
    )
    from elspeth.core.dag.wiring import WiredTransform
    from elspeth.plugins.infrastructure.power_automate_nonlive import PowerAutomateNonliveConstruction


class OutputConfigError(PluginConfigError):
    """A plugin settings error attributed to the output that supplied the options."""

    def __init__(self, output_name: str, error: PluginConfigError) -> None:
        super().__init__(
            f"Output {output_name!r}: {error}",
            cause=error.cause,
            plugin_class=error.plugin_class,
            plugin_name=error.plugin_name,
            component_type=error.component_type,
            field=error.field,
        )
        self.output_name = output_name


class PluginPlacementError(ValueError):
    """A configured plugin cannot be used at the authored pipeline position."""

    def __init__(self, message: str, *, component_id: str, component_type: str) -> None:
        super().__init__(message)
        self.component_id = component_id
        self.component_type = component_type


@dataclass(frozen=True, slots=True)
class PluginBundle:
    """Pre-instantiated plugin instances from configuration.

    Typed fields enable mypy checking and IDE autocomplete on all access sites.

    Per ADR-025 §1, the source surface is plural by contract. Callers iterate
    ``sources`` / ``source_settings_map`` keyed by source name; PluginBundle no
    longer exposes a singular ``source`` shim.
    """

    sources: Mapping[str, SourceProtocol]
    source_settings_map: Mapping[str, SourceSettings]
    transforms: Sequence[WiredTransform]
    sinks: Mapping[str, SinkProtocol]
    aggregations: Mapping[str, tuple[TransformProtocol, AggregationSettings]]
    sink_effect_bindings: Mapping[str, SinkEffectRuntimeBinding]
    collectors: Mapping[str, tuple[TransformProtocol, CollectorSettings]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        from elspeth.contracts.errors import OrchestrationInvariantError

        if not self.sources:
            raise OrchestrationInvariantError("PluginBundle requires at least one source")
        if set(self.sources) != set(self.source_settings_map):
            raise OrchestrationInvariantError(
                f"PluginBundle sources and source_settings_map keys must match. "
                f"sources={sorted(self.sources)}, source_settings_map={sorted(self.source_settings_map)}"
            )
        if set(self.sink_effect_bindings) != set(self.sinks):
            raise OrchestrationInvariantError("PluginBundle sink effect bindings must exactly match runtime sinks")
        for sink_name, binding in self.sink_effect_bindings.items():
            if binding.sink_name != sink_name or binding.sink is not self.sinks[sink_name]:
                raise OrchestrationInvariantError("PluginBundle sink effect binding must retain the exact named sink instance")
        freeze_fields(self, "sources", "source_settings_map", "transforms", "sinks", "aggregations", "sink_effect_bindings", "collectors")

    @property
    def sink_effect_modes(self) -> Mapping[str, str]:
        from types import MappingProxyType

        return MappingProxyType(
            {name: binding.effect_mode.value for name, binding in self.sink_effect_bindings.items() if binding.effect_mode is not None}
        )


def _refuse_export_onto_an_output(export_name: str, export_path: Path, sinks: Mapping[str, SinkProtocol]) -> None:
    """Refuse an audit export whose file is also the file of a pipeline output.

    The export is written alone and after the run: it would replace the rows of
    that output or fail because of them, whatever the output's own policy is.
    The graph build compares the pipeline outputs; the export is no part of it.
    """
    from elspeth.plugins.infrastructure.output_paths import local_write_target

    location = local_write_target(export_path, mode="write", collision_policy=None, file_format="audit export").location
    for name, sink in sinks.items():
        target = sink.write_target()
        if target is not None and target.location == location:
            raise PluginPlacementError(
                f"The audit export '{export_name}' and output '{name}' write to the same target: {export_path}. The export would "
                f"replace the rows of the output or fail because of them. Give the export its own path.",
                component_id=export_name,
                component_type="sink",
            )


def instantiate_plugins_from_config(
    config: ElspethSettings,
    *,
    preflight_mode: bool = False,
    sink_effect_purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH,
    power_automate_nonlive: PowerAutomateNonliveConstruction | None = None,
) -> PluginBundle:
    """Instantiate all plugins from configuration.

    Creates plugin instances before graph construction, enabling schema
    extraction from instance attributes.

    When preflight_mode=True, plugin constructors observe
    plugin_preflight_mode_enabled() and may defer side-effectful client setup
    to lifecycle/operation methods.
    """
    from elspeth.core.dag.wiring import WiredTransform
    from elspeth.plugins.infrastructure.base import aggregation_trigger_count_cap_error
    from elspeth.plugins.infrastructure.config_base import PathConfig
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

    manager = get_shared_plugin_manager()
    pa_sources = {name for name, entry in config.sources.items() if entry.plugin == "power_automate"}
    pa_sinks = {name for name, entry in config.sinks.items() if entry.plugin == "power_automate"}
    if pa_sources or pa_sinks or power_automate_nonlive is not None:
        from elspeth.plugins.infrastructure.power_automate_nonlive import PowerAutomateNonliveConstruction

        if config.run_mode is RunMode.LIVE:
            if power_automate_nonlive is not None:
                raise ValueError("live Power Automate construction cannot use an archived context")
        else:
            if type(power_automate_nonlive) is not PowerAutomateNonliveConstruction:
                raise TypeError("nonlive Power Automate requires its nominal archived construction context")
            if power_automate_nonlive.mode is not config.run_mode or power_automate_nonlive.source_run_id != config.replay_from:
                raise ValueError("nonlive Power Automate construction differs from run identity")
            if set(power_automate_nonlive.sources) != pa_sources or set(power_automate_nonlive.sinks) != pa_sinks:
                raise ValueError("nonlive Power Automate construction differs from configured components")
            for section, archived in ((config.sources, power_automate_nonlive.sources), (config.sinks, power_automate_nonlive.sinks)):
                for name, archived_options in archived.items():
                    if stable_hash(section[name].options) != archived_options.safe_options_hash:
                        raise ValueError("nonlive Power Automate options differ from admitted archive")

    with plugin_preflight_mode(preflight_mode):
        source_settings_by_name = config.sources

        sources = {}
        source_instance: SourceProtocol
        for source_name, source_config in source_settings_by_name.items():
            source_cls = manager.get_source_by_name(source_config.plugin)
            if source_config.plugin == "power_automate":
                from elspeth.contracts.source_read_verification import SourceReadVerificationPolicy
                from elspeth.plugins.sources.power_automate import PowerAutomateSource

                if source_cls is not PowerAutomateSource:
                    raise TypeError("Power Automate construction requires the exact reviewed builtin source")
                if power_automate_nonlive is not None:
                    power_automate_source = PowerAutomateSource.from_archived_options(
                        power_automate_nonlive.sources[source_name],
                        credential=power_automate_nonlive.source_credentials.get(source_name),
                    )
                else:
                    power_automate_source = PowerAutomateSource(dict(source_config.options))
                power_automate_source.source_read_verification_policy = SourceReadVerificationPolicy.POWER_AUTOMATE_CANONICAL_JSON_V1
                source_instance = power_automate_source
            else:
                source_instance = source_cls(dict(source_config.options))
            source_instance.on_success = source_config.on_success
            sources[source_name] = source_instance

        transforms: list[WiredTransform] = []
        for plugin_config in config.transforms:
            transform_cls = manager.get_transform_by_name(plugin_config.plugin)
            # A batch-aware plugin's process() takes a list of rows. Under
            # transforms: it would be handed one row and iterate its field
            # names, aborting the run on every row. Decided on the CLASS,
            # before construction, as the aggregation and collector arms below
            # are (elspeth-98a0a9e732); the composer's Stage-1 placement rule
            # (_batch_aware_placement_error) reads the same two declarations.
            if transform_cls.is_batch_aware and not transform_cls.supports_row_mode_when_batch_aware:
                raise PluginPlacementError(
                    f"Transform '{plugin_config.name}' uses transform '{plugin_config.plugin}' which is "
                    f"batch-aware: it processes a whole batch of rows at once and does not support row mode. "
                    f"Declare it under aggregations: (with a trigger) or collectors: (as a scope closer), "
                    f"not transforms:.",
                    component_id=plugin_config.name,
                    component_type="transform",
                )
            transform = transform_cls(dict(plugin_config.options))
            if plugin_config.plugin == "llm":
                from elspeth.core.llm_profiles import require_lowered_llm_profile_alias
                from elspeth.plugins.transforms.llm.transform import LLMTransform

                candidate: object = transform
                if isinstance(candidate, LLMTransform):
                    candidate.step_name = plugin_config.name
                    alias = require_lowered_llm_profile_alias(plugin_config.options)
                    if alias is not None:
                        candidate.key_entry = config.llm_profiles[alias].credential_ref
            transform.on_success = plugin_config.on_success
            transform.on_error = plugin_config.on_error
            transforms.append(WiredTransform(plugin=transform, settings=plugin_config))

        aggregations = {}
        for agg_config in config.aggregations:
            transform_cls = manager.get_transform_by_name(agg_config.plugin)
            # Aggregations require transforms that can consume multiple rows.
            # A non-batch-aware transform would silently ignore the trigger.
            # Decided on the CLASS, before construction: is_batch_aware is a
            # class attribute, and a plugin that is illegal for this node kind
            # must be refused for THAT reason, not for whatever its own config
            # validator happens to reject first (elspeth-98a0a9e732).
            if not transform_cls.is_batch_aware:
                raise PluginPlacementError(
                    f"Aggregation '{agg_config.name}' uses transform '{agg_config.plugin}' "
                    f"which has is_batch_aware=False. Aggregations require batch-aware "
                    f"transforms that can process multiple rows at once. "
                    f"Use a batch-aware transform like 'batch_stats' or 'batch_replicate', "
                    f"or set is_batch_aware=True on your custom transform.",
                    component_id=agg_config.name,
                    component_type="aggregation",
                )
            # output_mode: passthrough continues each buffered token with its
            # own output row, so it carries only a plugin whose flush emits
            # exactly one row per buffered row. Any other plugin would end the
            # run on its first flush. Decided on the class declaration, before
            # construction; the composer's placement rule reads the same one.
            if agg_config.output_mode is OutputMode.PASSTHROUGH and not transform_cls.flush_emits_one_row_per_buffered_row:
                raise PluginPlacementError(
                    f"Aggregation '{agg_config.name}' uses transform '{agg_config.plugin}' with output_mode: "
                    f"passthrough, but '{agg_config.plugin}' does not declare that its flush emits exactly one row "
                    f"per buffered row, which is what passthrough carries. Use output_mode: transform, so the rows "
                    f"its flush emits become new downstream tokens. A custom batch plugin whose flush does emit one "
                    f"row per buffered row declares flush_emits_one_row_per_buffered_row = True on its class.",
                    component_id=agg_config.name,
                    component_type="aggregation",
                )
            if transform_cls.requires_complete_source_batch and (
                agg_config.trigger.has_count or agg_config.trigger.has_timeout or agg_config.trigger.has_condition
            ):
                raise PluginPlacementError(
                    f"Aggregation '{agg_config.name}' uses '{agg_config.plugin}', which requires an EOF-only trigger; omit trigger or use {{}}",
                    component_id=agg_config.name,
                    component_type="aggregation",
                )
            # A count trigger above the plugin's declared batch cap fails
            # every full batch at flush; refuse it here, from the class
            # declaration, so it never reaches a run. The composer's
            # placement rule reads the same declaration.
            batch_cap_error = aggregation_trigger_count_cap_error(
                agg_config.name, agg_config.plugin, transform_cls.max_batch_rows, agg_config.trigger.count
            )
            if batch_cap_error is not None:
                raise PluginPlacementError(batch_cap_error, component_id=agg_config.name, component_type="aggregation")
            transform = transform_cls(dict(agg_config.options))
            transform.on_success = agg_config.on_success
            transform.on_error = agg_config.on_error

            aggregations[agg_config.name] = (transform, agg_config)

        collectors = {}
        for collector_config in config.collectors:
            transform_cls = manager.get_transform_by_name(collector_config.plugin)
            # Same ordering as the aggregation arm: the kind verdict comes
            # from the class, before the plugin's own constructor can fail on
            # its config and hide the real problem (elspeth-98a0a9e732).
            if not transform_cls.is_batch_aware:
                raise PluginPlacementError(
                    f"Collector '{collector_config.name}' uses transform '{collector_config.plugin}' "
                    f"which has is_batch_aware=False. Collectors reuse the batch-transform plugin "
                    f"contract and require batch-aware plugins.",
                    component_id=collector_config.name,
                    component_type="collector",
                )
            # A collector flushes on end_of_group, so it has no aggregation
            # flush window to put on ctx.aggregation_batch; a plugin that
            # reads one would abort on every group (the composer mirror is the
            # collector arm of _batch_aware_placement_error).
            if transform_cls.requires_aggregation_batch_context:
                raise PluginPlacementError(
                    f"Collector '{collector_config.name}' uses transform '{collector_config.plugin}' which "
                    f"requires an aggregation flush window (its trigger and row positions); a collector's "
                    f"end_of_group flush does not have one. Close the scope with a batch-aware plugin that reads "
                    f"no flush window; to keep this plugin, declare it under aggregations: (with a trigger) "
                    f"downstream of the collector.",
                    component_id=collector_config.name,
                    component_type="collector",
                )
            transform = transform_cls(dict(collector_config.options))
            transform.on_success = collector_config.on_success
            collectors[collector_config.name] = (transform, collector_config)

        from elspeth.plugins.infrastructure.base import BaseSink

        sinks = {}
        sink: SinkProtocol
        sink_effect_bindings = {}
        delayed_export_sink = config.landscape.export.sink if config.landscape.export.enabled else None
        export_path: Path | None = None
        for sink_name, sink_config in config.sinks.items():
            sink_cls = manager.get_sink_by_name(sink_config.plugin)
            if sink_name == delayed_export_sink:
                if issubclass(sink_cls, BaseSink):
                    options = dict(sink_config.options)
                    config_model = sink_cls.get_config_model(options)
                    if config_model is not None:
                        export_config = config_model.from_dict(options, plugin_name=sink_config.plugin)
                        if isinstance(export_config, PathConfig):
                            export_path = export_config.resolved_path()
                continue
            http_post_factory = None
            if sink_config.plugin == "power_automate":
                from elspeth.plugins.sinks.power_automate import PowerAutomateSink

                if sink_cls is not PowerAutomateSink:
                    raise TypeError("Power Automate construction requires the exact reviewed builtin sink")
                if power_automate_nonlive is not None:
                    sink = PowerAutomateSink.from_archived_options(power_automate_nonlive.sinks[sink_name])
                else:
                    power_automate_sink = PowerAutomateSink(dict(sink_config.options))
                    http_post_factory = power_automate_sink.make_http_post_factory()
                    sink = power_automate_sink
            else:
                try:
                    sink = sink_cls(dict(sink_config.options))
                except PluginConfigError as exc:
                    if sink_config.plugin != "csv":
                        raise
                    raise OutputConfigError(sink_name, exc) from exc
            sinks[sink_name] = sink
            sinks[sink_name]._on_write_failure = sink_config.on_write_failure
            resolved_mode = (
                sink_cls._resolve_sink_effect_mode(dict(sink_config.options), purpose=sink_effect_purpose)
                if issubclass(sink_cls, BaseSink)
                else None
            )
            if resolved_mode is not None and type(resolved_mode) is not ResolvedSinkEffectMode:
                raise TypeError("Sink _resolve_sink_effect_mode must return ResolvedSinkEffectMode or None")
            sink_effect_bindings[sink_name] = SinkEffectRuntimeBinding(
                sink_name=sink_name,
                sink=sink,
                sink_type=type(sink),
                config_fingerprint=stable_hash(dict(sink_config.options)),
                purpose=sink_effect_purpose,
                effect_mode=resolved_mode,
                http_post_factory=http_post_factory,
            )
        if delayed_export_sink is not None and export_path is not None:
            _refuse_export_onto_an_output(delayed_export_sink, export_path, sinks)

        bundle = PluginBundle(
            sources=sources,
            source_settings_map=source_settings_by_name,
            transforms=transforms,
            sinks=sinks,
            aggregations=aggregations,
            sink_effect_bindings=sink_effect_bindings,
            collectors=collectors,
        )

    # Value-source compliance check. Single source of truth: every entry point
    # that builds a runtime bundle passes through this function, so hand-authored
    # YAML with hallucinated values is rejected at construction time.
    from elspeth.engine.orchestrator.preflight import validate_value_source_compliance

    validate_value_source_compliance(
        _value_source_wired_transforms(bundle),
        sources=bundle.sources,
    )
    return bundle


def _expand_env_placeholders_for_raw_preflight(
    options: Mapping[str, object],
    *,
    deferrable_env_vars: frozenset[str],
) -> tuple[dict[str, object], bool]:
    """Expand ``${VAR}``/``${VAR:-default}`` for pre-secret-loading preflight checks.

    Mirrors the loader's ``_expand_env_vars`` semantics (same placeholder
    pattern, environment-first resolution, ``:-`` defaults, and unset-variable
    failure) with one difference: a variable named in ``deferrable_env_vars``
    (declared to be populated later by the Key Vault secret-loading phase,
    which overrides any current process value) cannot be known yet, so its
    placeholder is left literal and the returned ``fully_resolved`` flag is
    False. Callers must treat a not-fully-resolved value as
    unvalidatable-yet and defer to the post-expansion gates.

    Deferral is checked before the process environment because the secret
    loader overrides existing environment values: validating against a value
    the loader is about to replace would validate the wrong configuration.

    Returns:
        Tuple of (expanded options, fully_resolved).

    Raises:
        ValueError: A referenced variable is unset, has no default, and is not
            deferrable — the same failure the loader itself would raise later.
    """
    expanded: dict[str, object] = {}
    fully_resolved = True
    for key, entry in options.items():
        expanded[key], entry_resolved = _expand_env_placeholder_value(entry, deferrable_env_vars=deferrable_env_vars)
        fully_resolved = fully_resolved and entry_resolved
    return expanded, fully_resolved


@trust_boundary(
    tier=3,
    source="raw sink option values (untrusted, pre-pydantic YAML/JSON) walked for ${VAR} placeholders before secret loading",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "raises ValueError for a ${VAR} placeholder in any nested str whose variable is unset, has no default, "
        "and is not deferrable; every other value shape is returned unchanged"
    ),
    test_ref="tests/unit/plugins/infrastructure/test_runtime_factory.py::test_expand_env_placeholder_value_rejects_unset_variable",
    test_fingerprint="e2720d03d06785e90247f1f6f6418ca25183415ebb95d8b58f9d06e5615d4525",
)
def _expand_env_placeholder_value(value: object, *, deferrable_env_vars: frozenset[str]) -> tuple[object, bool]:
    """Expand one raw option value; nested mappings and lists recurse."""
    if isinstance(value, str):
        return _expand_env_placeholder_string(value, deferrable_env_vars=deferrable_env_vars)
    if isinstance(value, Mapping):
        return _expand_env_placeholders_for_raw_preflight(value, deferrable_env_vars=deferrable_env_vars)
    if isinstance(value, list):
        entries: list[object] = []
        fully_resolved = True
        for entry in value:
            expanded, entry_resolved = _expand_env_placeholder_value(entry, deferrable_env_vars=deferrable_env_vars)
            entries.append(expanded)
            fully_resolved = fully_resolved and entry_resolved
        return entries, fully_resolved
    return value, True


def _expand_env_placeholder_string(text: str, *, deferrable_env_vars: frozenset[str]) -> tuple[str, bool]:
    import os
    import re

    from elspeth.core.config import _ENV_VAR_PATTERN

    fully_resolved = True

    def replacer(match: re.Match[str]) -> str:
        nonlocal fully_resolved
        var_name = match.group(1)
        default = match.group(2)  # None if no default specified
        if var_name in deferrable_env_vars:
            fully_resolved = False
            return match.group(0)
        if var_name in os.environ:
            return os.environ[var_name]
        if default is not None:
            return default
        raise ValueError(
            f"Required environment variable '{var_name}' is not set. "
            f"Either set the variable or use ${{{var_name}:-default}} syntax for optional values."
        )

    return _ENV_VAR_PATTERN.sub(replacer, text), fully_resolved


@trust_boundary(
    tier=3,
    source="web/CLI-authored raw pipeline configuration mapping (untrusted, pre-pydantic YAML/JSON)",
    source_param="raw_config",
    suppresses=("R5",),
    invariant=(
        "raises ValueError for every raw_config-derived shape deviation across 'sinks', its "
        "named entries, their 'plugin' and 'options'; never silently defaults or skips a malformed entry"
    ),
    test_ref="tests/unit/plugins/infrastructure/test_runtime_factory.py::test_validate_sink_effect_eligibility_rejects_non_mapping_sinks",
    test_fingerprint="e54d5759fd061a58136b1da749152d310620cd074d2c34641e9ed7aeb6340767",
)
def validate_sink_effect_eligibility_from_raw_config(
    raw_config: Mapping[str, object],
    *,
    purpose: SinkEffectExecutionPurpose,
    expand_env_placeholders: bool = False,
    deferrable_env_vars: frozenset[str] = frozenset(),
) -> Mapping[str, ResolvedSinkEffectMode]:
    """Reject ineligible adapter classes before credentials or constructors.

    This deliberately reads only the bounded ``sinks`` and delayed-export
    selection. Mode interpretation remains adapter-owned through
    ``BaseSink._resolve_sink_effect_mode``; framework code never guesses from
    generic option names.

    When ``expand_env_placeholders`` is True, the loader's supported ``${VAR}``
    / ``${VAR:-default}`` expansion is applied to each selected sink's options
    before configuration-dependent mode, URL, or dialect resolution
    (elspeth-19f2382cf4). Variables named in ``deferrable_env_vars`` are only
    populated by the later secret-loading phase (which overrides any current
    process value), so a sink whose options still reference one is skipped
    here — the post-expansion admission gates re-run adapter mode resolution
    against the fully loaded configuration and remain authoritative. The flag
    defaults to False so in-memory (web-authored) configurations keep treating
    placeholders as literal data rather than host-environment lookups.
    """
    from elspeth.contracts.sink_effects import SinkEffectInputKind
    from elspeth.plugins.infrastructure.base import BaseSink
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    if type(purpose) is not SinkEffectExecutionPurpose:
        raise TypeError("Sink effect eligibility purpose must be exact SinkEffectExecutionPurpose")
    if type(expand_env_placeholders) is not bool:
        raise TypeError("Sink effect eligibility expand_env_placeholders must be an exact bool")
    if type(deferrable_env_vars) is not frozenset or any(type(name) is not str for name in deferrable_env_vars):
        raise TypeError("Sink effect eligibility deferrable_env_vars must be an exact frozenset of strings")
    if deferrable_env_vars and not expand_env_placeholders:
        raise ValueError("Sink effect eligibility deferrable_env_vars requires expand_env_placeholders=True")
    if "sinks" not in raw_config:
        raise ValueError("'sinks' must be a mapping/object for sink effect eligibility")
    raw_sinks = raw_config["sinks"]
    if not isinstance(raw_sinks, Mapping):
        raise ValueError("'sinks' must be a mapping/object for sink effect eligibility")
    for raw_sink_name in raw_sinks:
        if not isinstance(raw_sink_name, str) or not raw_sink_name:
            raise ValueError("Sink names must be non-empty strings for sink effect eligibility")

    # landscape.export is expanded exactly as the loader expands the whole tree
    # (sweep finding #104): ``enabled: ${EXPORT_ON:-true}`` and
    # ``sink: ${AUDIT_SINK}`` mean what the loader will make of them.
    export_settings = validate_landscape_export_settings_from_raw_config(
        raw_config,
        expand_env_placeholders=expand_env_placeholders,
        deferrable_env_vars=deferrable_env_vars,
    )
    delayed_export_name: str | None = None
    if export_settings.enabled and export_settings.sink:
        delayed_export_name = export_settings.sink
    if delayed_export_name is not None and delayed_export_name not in raw_sinks:
        if expand_env_placeholders and _references_deferrable_env_var(delayed_export_name, deferrable_env_vars):
            # The export sink's NAME is only known after the secret-loading
            # phase, so this raw gate cannot tell the export sink from the
            # pipeline sinks. Defer the whole gate, as for a sink whose options
            # reference a deferred secret: the post-expansion admission gates
            # re-run eligibility against the loaded configuration.
            return {}
        raise ValueError(f"landscape.export.sink {delayed_export_name!r} is not one of the configured sinks: {sorted(raw_sinks)}")

    if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
        if delayed_export_name is None:
            raise ValueError("Enabled audit export with a named sink is required for audit-export eligibility")
        selected_names = (delayed_export_name,)
        required_input_kind = SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT
    else:
        selected_names = tuple(name for name in raw_sinks if name != delayed_export_name)
        required_input_kind = SinkEffectInputKind.PIPELINE_MEMBERS

    manager = None
    modes: dict[str, ResolvedSinkEffectMode] = {}
    for sink_name in selected_names:
        component = raw_sinks[sink_name]
        if not isinstance(component, Mapping):
            raise ValueError(f"Sink {sink_name!r} must be a mapping/object")
        if "plugin" not in component:
            raise ValueError(f"Sink {sink_name!r} plugin must be a non-empty string")
        plugin_name = component["plugin"]
        if not isinstance(plugin_name, str) or not plugin_name:
            raise ValueError(f"Sink {sink_name!r} plugin must be a non-empty string")
        raw_options = component["options"] if "options" in component else {}
        if not isinstance(raw_options, Mapping):
            raise ValueError(f"Sink {sink_name!r} options must be a mapping/object")
        options = dict(raw_options)
        if expand_env_placeholders:
            expanded_options, fully_resolved = _expand_env_placeholders_for_raw_preflight(
                options,
                deferrable_env_vars=deferrable_env_vars,
            )
            if not fully_resolved:
                # These options reference secrets that exist only after the
                # secret-loading phase; this raw gate cannot resolve the
                # adapter mode yet. The post-expansion admission gates re-run
                # adapter mode resolution and remain authoritative.
                continue
            options = expanded_options
        if manager is None:
            manager = get_shared_plugin_manager()
        sink_type = manager.get_sink_by_name(plugin_name)
        mode: ResolvedSinkEffectMode | None = None
        if issubclass(sink_type, BaseSink):
            try:
                mode = sink_type._resolve_sink_effect_mode(options, purpose=purpose)
            except PluginConfigError as exc:
                if plugin_name != "csv":
                    raise
                raise OutputConfigError(sink_name, exc) from exc
            if mode is not None and type(mode) is not ResolvedSinkEffectMode:
                raise TypeError("Sink _resolve_sink_effect_mode must return ResolvedSinkEffectMode or None")
        validate_sink_effect_type_capability(
            sink_type,
            mode.value if mode is not None else "",
            required_input_kind,
        )
        if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
            validate_audit_export_sink_type_capability(sink_type, AuditExportFormat(export_settings.format))
        assert mode is not None
        modes[sink_name] = mode
    return modes


@trust_boundary(
    tier=3,
    source="web/CLI-authored raw pipeline configuration mapping (untrusted, pre-pydantic YAML/JSON)",
    source_param="raw_config",
    suppresses=("R5",),
    invariant=(
        "raises ValueError unless 'landscape' and 'landscape.export', when present, are mappings; "
        "never silently defaults a malformed section"
    ),
    test_ref="tests/unit/plugins/infrastructure/test_runtime_factory.py::test_validate_landscape_export_settings_rejects_non_mapping_landscape",
    test_fingerprint="00ad72be64f927816212e8328687e5d7fc78a80c757a5ee5997cb5dd60acc5b6",
)
def validate_landscape_export_settings_from_raw_config(
    raw_config: Mapping[str, object],
    *,
    expand_env_placeholders: bool = False,
    deferrable_env_vars: frozenset[str] = frozenset(),
) -> LandscapeExportSettings:
    """Normalize bounded raw export settings through the authoritative model.

    With ``expand_env_placeholders`` the loader's ``${VAR}`` /
    ``${VAR:-default}`` expansion is applied to ``landscape.export`` first, as
    the loader applies it to the whole tree. A placeholder naming a variable in
    ``deferrable_env_vars`` is left as written (the secret-loading phase
    populates it later). The default keeps in-memory (web-authored)
    configurations treating placeholders as literal data.
    """
    from elspeth.core.config import LandscapeExportSettings

    if "landscape" not in raw_config:
        return LandscapeExportSettings()
    raw_landscape = raw_config["landscape"]
    if not isinstance(raw_landscape, Mapping):
        raise ValueError("'landscape' must be a mapping/object before sink effect eligibility")
    if "export" not in raw_landscape:
        return LandscapeExportSettings()
    raw_export = raw_landscape["export"]
    if not isinstance(raw_export, Mapping):
        raise ValueError("'landscape.export' must be a mapping/object before sink effect eligibility")
    export_options = dict(raw_export)
    if expand_env_placeholders:
        export_options, _fully_resolved = _expand_env_placeholders_for_raw_preflight(
            export_options,
            deferrable_env_vars=deferrable_env_vars,
        )
    return LandscapeExportSettings.model_validate(export_options)


def _references_deferrable_env_var(text: str, deferrable_env_vars: frozenset[str]) -> bool:
    """Whether ``text`` still holds a ``${VAR}`` placeholder for a deferred variable."""
    from elspeth.core.config import _ENV_VAR_PATTERN

    return any(match.group(1) in deferrable_env_vars for match in _ENV_VAR_PATTERN.finditer(text))


def _value_source_wired_transforms(bundle: PluginBundle) -> tuple[WiredTransform, ...]:
    """Return ordinary, aggregation-backed, and collector-backed transforms for value-source checks."""
    from elspeth.core.dag.wiring import WiredTransform

    aggregation_transforms = tuple(
        WiredTransform(plugin=transform, settings=cast("TransformSettings", agg_settings))
        for transform, agg_settings in bundle.aggregations.values()
    )
    collector_transforms = tuple(
        WiredTransform(plugin=transform, settings=cast("TransformSettings", collector_settings))
        for transform, collector_settings in bundle.collectors.values()
    )
    return (*bundle.transforms, *aggregation_transforms, *collector_transforms)


def make_sink_factory(config: ElspethSettings) -> Callable[[str], SinkEffectRuntimeBinding]:
    """Create a factory that produces fresh sink instances from config.

    Used by the export phase, which runs after the pipeline's sinks have
    already been closed. The factory creates a new, unstarted instance each time
    it is called. Delayed export sinks are constructed in preflight mode so
    compliant constructors defer credential and client initialization until
    after the export lifecycle capability gate.
    """
    from elspeth.engine._best_effort import best_effort
    from elspeth.plugins.infrastructure.base import BaseSink
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

    def factory(sink_name: str) -> SinkEffectRuntimeBinding:
        if sink_name not in config.sinks:
            raise ValueError(f"Export sink '{sink_name}' not found in sink configuration")
        sink_config = config.sinks[sink_name]
        manager = get_shared_plugin_manager()
        sink_cls = manager.get_sink_by_name(sink_config.plugin)
        sink = None
        try:
            with plugin_preflight_mode(True):
                sink = sink_cls(dict(sink_config.options))
            sink._on_write_failure = sink_config.on_write_failure
            resolved_mode = None
            publication_preflight = None
            if issubclass(sink_cls, BaseSink):
                resolved_mode = sink_cls._resolve_sink_effect_mode(
                    dict(sink_config.options),
                    purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT,
                )
                export_format = AuditExportFormat(config.landscape.export.format)
                publication_preflight = cast(BaseSink, sink)._resolve_audit_export_publication_preflight(export_format)
            if resolved_mode is not None and type(resolved_mode) is not ResolvedSinkEffectMode:
                raise TypeError("Sink _resolve_sink_effect_mode must return ResolvedSinkEffectMode or None")
            return SinkEffectRuntimeBinding(
                sink_name=sink_name,
                sink=sink,
                sink_type=type(sink),
                config_fingerprint=stable_hash(dict(sink_config.options)),
                purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT,
                effect_mode=resolved_mode,
                audit_export_publication_preflight=publication_preflight,
            )
        except BaseException:
            if sink is not None:
                with best_effort("Close failed audit export sink"):
                    sink.close()
            raise

    return factory
