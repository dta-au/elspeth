"""Direct unit tests for runtime_factory's raw-config Tier-3 boundary helpers.

These call ``validate_sink_effect_eligibility_from_raw_config`` and
``validate_landscape_export_settings_from_raw_config`` directly (not through
the CLI/execution-service callers that already exercise them end-to-end) so
the ``@trust_boundary`` honesty gate has a raising assertion that invokes the
decorated symbol through its declared ``source_param`` without one level of
indirection.
"""

import pytest

from elspeth.config_loading import load_settings_from_config_dict
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.runtime_factory import (
    _expand_env_placeholder_value,
    instantiate_plugins_from_config,
    validate_landscape_export_settings_from_raw_config,
    validate_sink_effect_eligibility_from_raw_config,
)


def test_validate_sink_effect_eligibility_rejects_non_mapping_sinks():
    with pytest.raises(ValueError, match="'sinks' must be a mapping"):
        validate_sink_effect_eligibility_from_raw_config(
            {"sinks": ["not", "a", "mapping"]},
            purpose=SinkEffectExecutionPurpose.FRESH,
        )


def test_validate_landscape_export_settings_rejects_non_mapping_landscape():
    with pytest.raises(ValueError, match="'landscape' must be a mapping"):
        validate_landscape_export_settings_from_raw_config({"landscape": "not-a-mapping"})


def test_expand_env_placeholder_value_rejects_unset_variable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ELSPETH_B14_UNSET_PLACEHOLDER", raising=False)
    with pytest.raises(ValueError, match="Required environment variable 'ELSPETH_B14_UNSET_PLACEHOLDER' is not set"):
        _expand_env_placeholder_value(
            {"nested": ["${ELSPETH_B14_UNSET_PLACEHOLDER}"]},
            deferrable_env_vars=frozenset(),
        )


def test_expand_env_placeholder_value_defers_secret_loaded_variables(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ELSPETH_B14_STALE", "stale-process-value")
    expanded, fully_resolved = _expand_env_placeholder_value(
        {"url": "${ELSPETH_B14_STALE}", "count": 3, "tags": ["${ELSPETH_B14_MISSING:-fallback}"]},
        deferrable_env_vars=frozenset({"ELSPETH_B14_STALE"}),
    )
    assert expanded == {"url": "${ELSPETH_B14_STALE}", "count": 3, "tags": ["fallback"]}
    assert fully_resolved is False


# elspeth-98a0a9e732 — an illegal node kind is reported BEFORE the plugin is
# constructed. ``llm`` is not batch-aware, so it is illegal as an aggregation
# and as a collector; these options also fail the llm constructor's own
# validation (no ``provider``), which is the message the author used to see
# instead of the kind error. The kind check reads ``is_batch_aware`` off the
# CLASS, so no instance is needed to answer it.
_ILLEGAL_LLM_OPTIONS = {"prompt_template": "Summarise {{ row.item }}", "schema": {"mode": "observed"}}

_BASE_DOC: dict[str, object] = {
    "sources": {
        "main": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {"path": "in.csv", "on_validation_failure": "discard", "schema": {"mode": "observed"}},
        }
    },
    "sinks": {"out": {"plugin": "json", "options": {"path": "out.json", "schema": {"mode": "observed"}}, "on_write_failure": "discard"}},
    "transforms": [
        {
            "name": "explode",
            "plugin": "json_explode",
            "input": "rows",
            "on_success": "pages",
            "on_error": "discard",
            "options": {"array_field": "items", "schema": {"mode": "observed"}},
        },
    ],
}


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("invalid", [{"encoding": "no-such-codec"}, {"delimiter": "too long"}, {"headers": {"id": "x__fallback"}}])
def test_csv_output_config_error(raw: bool, invalid: dict[str, object]) -> None:
    options = {"path": "result.csv", "schema": {"mode": "observed"}, **invalid}
    doc = {**_BASE_DOC, "sinks": {"report": {"plugin": "csv", "options": options, "on_write_failure": "discard"}}}
    with pytest.raises(PluginConfigError) as caught:
        if raw:
            validate_sink_effect_eligibility_from_raw_config(doc, purpose=SinkEffectExecutionPurpose.FRESH)
        else:
            instantiate_plugins_from_config(load_settings_from_config_dict(doc), preflight_mode=True)
    error = caught.value
    assert "Output 'report'" in str(error)
    assert (error.plugin_name, error.plugin_class, error.component_type) == ("csv", "CSVSinkConfig", "sink")
    assert error.cause and next(iter(invalid)) in error.cause


def _settings_with_illegal_llm_aggregation():
    return load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "aggregations": [
                {
                    "name": "digest",
                    "plugin": "llm",
                    "input": "pages",
                    "on_success": "out",
                    "on_error": "discard",
                    "trigger": {"count": 2},
                    "options": _ILLEGAL_LLM_OPTIONS,
                }
            ],
        }
    )


def _settings_with_illegal_llm_collector():
    return load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "collectors": [{"name": "digest", "plugin": "llm", "input": "pages", "on_success": "out", "options": _ILLEGAL_LLM_OPTIONS}],
            "scopes": [{"name": "document", "opener": "explode", "closer": "digest", "policy": "require_all"}],
        }
    )


def test_illegal_aggregation_reports_the_node_kind_not_the_plugins_config_error():
    with pytest.raises(ValueError, match=r"Aggregation 'digest' uses transform 'llm' which has is_batch_aware=False") as excinfo:
        instantiate_plugins_from_config(_settings_with_illegal_llm_aggregation(), preflight_mode=True)
    assert "provider" not in str(excinfo.value)  # the llm constructor never ran


def test_illegal_collector_reports_the_node_kind_not_the_plugins_config_error():
    with pytest.raises(ValueError, match=r"Collector 'digest' uses transform 'llm' which has is_batch_aware=False") as excinfo:
        instantiate_plugins_from_config(_settings_with_illegal_llm_collector(), preflight_mode=True)
    assert "provider" not in str(excinfo.value)  # the llm constructor never ran


# elspeth-5887fb7928 AC-R4 — two placements that used to pass ``validate`` and
# abort every row or group at run time. Both verdicts come from the plugin
# CLASS, before construction, so the options below — which the plugin's own
# constructor would reject (batch_stats has no value_field; report_assemble
# has no text_field) — never get the chance to report a config error instead.
_UNCONSTRUCTIBLE_OPTIONS = {"schema": {"mode": "observed"}}


def test_batch_plugin_under_transforms_reports_the_placement_not_the_plugins_config_error():
    settings = load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "transforms": [
                {
                    "name": "stats",
                    "plugin": "batch_stats",
                    "input": "rows",
                    "on_success": "out",
                    "on_error": "discard",
                    "options": _UNCONSTRUCTIBLE_OPTIONS,
                }
            ],
        }
    )
    with pytest.raises(ValueError, match=r"Transform 'stats' uses transform 'batch_stats' which is batch-aware") as excinfo:
        instantiate_plugins_from_config(settings, preflight_mode=True)
    assert "value_field" not in str(excinfo.value)  # the batch_stats constructor never ran


def test_flush_window_plugin_as_collector_reports_the_placement_not_the_plugins_config_error():
    settings = load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "collectors": [
                {"name": "digest", "plugin": "report_assemble", "input": "pages", "on_success": "out", "options": _UNCONSTRUCTIBLE_OPTIONS}
            ],
            "scopes": [{"name": "document", "opener": "explode", "closer": "digest", "policy": "require_all"}],
        }
    )
    with pytest.raises(
        ValueError, match=r"Collector 'digest' uses transform 'report_assemble' which requires an aggregation flush window"
    ) as excinfo:
        instantiate_plugins_from_config(settings, preflight_mode=True)
    assert "text_field" not in str(excinfo.value)  # the report_assemble constructor never ran


def test_registered_aggregation_window_requirements_are_exact():
    """EOF duplicate comparison and report windows cannot run as collectors."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    assert {cls.name for cls in transforms if cls.requires_aggregation_batch_context} == {
        "batch_duplicate_annotator",
        "report_assemble",
    }
    # Positive control: the registry is populated and batch plugins are in it.
    assert len({cls.name for cls in transforms if cls.is_batch_aware}) >= 13


def test_every_registered_batch_plugin_states_whether_passthrough_can_carry_it():
    """flush_emits_one_row_per_buffered_row is ONE authority, stated in each batch plugin's own class body.

    batch_rank emits every buffered row (an unranked one with a null rank),
    and batch_duplicate_annotator retains every compared member. Every other
    one reduces the batch, replicates rows, or
    (batch_outlier_annotator) skips rows whose value is null or non-finite, so
    passthrough admits none of them.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    batch_plugins = [cls for cls in get_shared_plugin_manager().get_transforms() if cls.is_batch_aware]
    assert len(batch_plugins) >= 13  # positive control: the registry is populated
    undeclared = sorted(cls.name for cls in batch_plugins if "flush_emits_one_row_per_buffered_row" not in cls.__dict__)
    assert undeclared == []
    assert sorted(cls.name for cls in batch_plugins if cls.flush_emits_one_row_per_buffered_row) == [
        "batch_duplicate_annotator",
        "batch_rank",
    ]


def test_the_passthrough_declaration_census_sees_a_declaring_plugin(monkeypatch):
    """Positive control for the census above: a plugin that declares True is reported."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    batch_stats_cls = get_shared_plugin_manager().get_transform_by_name("batch_stats")
    monkeypatch.setattr(batch_stats_cls, "flush_emits_one_row_per_buffered_row", True)
    batch_plugins = [cls for cls in get_shared_plugin_manager().get_transforms() if cls.is_batch_aware]
    assert sorted(cls.name for cls in batch_plugins if cls.flush_emits_one_row_per_buffered_row) == [
        "batch_duplicate_annotator",
        "batch_rank",
        "batch_stats",
    ]


def test_a_passthrough_aggregation_reports_the_output_mode_not_the_plugins_config_error():
    settings = load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "aggregations": [
                {
                    "name": "stats",
                    "plugin": "batch_stats",
                    "input": "rows",
                    "on_success": "out",
                    "on_error": "discard",
                    "trigger": {"count": 3},
                    "output_mode": "passthrough",
                    "options": _UNCONSTRUCTIBLE_OPTIONS,
                }
            ],
        }
    )
    with pytest.raises(ValueError, match=r"Aggregation 'stats' uses transform 'batch_stats' with output_mode: passthrough") as excinfo:
        instantiate_plugins_from_config(settings, preflight_mode=True)
    assert "value_field" not in str(excinfo.value)  # the batch_stats constructor never ran
    # The refusal states what is true of any undeclared plugin — it does not
    # DECLARE the capability — and names the declaration a custom 1:1 plugin
    # author sets (P5 review r1 F3).
    assert "does not declare that its flush emits exactly one row per buffered row" in str(excinfo.value)
    assert "declares flush_emits_one_row_per_buffered_row = True on its class" in str(excinfo.value)


def test_a_passthrough_aggregation_of_the_declaring_batch_rank_is_admitted():
    """Control for the refusal above: batch_rank declares the capability, so the same aggregation builds."""
    settings = load_settings_from_config_dict(
        {
            **_BASE_DOC,
            "aggregations": [
                {
                    "name": "rank",
                    "plugin": "batch_rank",
                    "input": "rows",
                    "on_success": "out",
                    "on_error": "discard",
                    "trigger": {"count": 3},
                    "output_mode": "passthrough",
                    "options": {"schema": {"mode": "observed"}, "value_field": "score"},
                }
            ],
        }
    )
    plugins = instantiate_plugins_from_config(settings, preflight_mode=True)
    assert [aggregation.name for aggregation, _settings in plugins.aggregations.values()] == ["batch_rank"]
