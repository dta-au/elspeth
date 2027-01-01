"""The Composer tells a batch step's row limit and never refuses the step for it."""

import pytest

from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_tools import _empty_state, execute_tool
from tests.unit.web.composer.test_validation_guidance_catalogue import _valid_pipeline_args


@pytest.mark.parametrize("plugin", ["batch_rank", "batch_duplicate_annotator", "batch_stats"])
@pytest.mark.parametrize(
    "trigger",
    [None, {}, {"count": 10}, {"timeout_seconds": 60}, {"condition": "row['batch_count'] >= 5000"}, {"count": 4096, "timeout_seconds": 60}],
    ids=["none", "end", "count", "timeout", "condition", "bounded"],
)
def test_the_limit_is_told_without_a_count(plugin: str, trigger: dict[str, object] | None) -> None:
    arguments = _valid_pipeline_args()
    options = get_shared_plugin_manager().get_transform_by_name(plugin).probe_config()
    if plugin == "batch_duplicate_annotator":
        options = {"schema": {"mode": "observed"}, "rules": [{"name": "d", "cells": [{"field": "text"}]}]}
    node = arguments["nodes"][0] | {"node_type": "aggregation", "plugin": plugin, "options": options}
    if trigger is not None:
        node["trigger"] = trigger
    result = execute_tool("set_pipeline", arguments | {"nodes": [node]}, _empty_state(), create_catalog_service())
    if plugin == "batch_duplicate_annotator" and trigger:
        assert not result.validation.is_valid
        return
    assert result.success and result.validation.is_valid, result.validation.errors
    told = [warning for warning in result.validation.warnings if "4096" in warning.message]
    assert len(told) == (1 if "count" not in (trigger or {}) and plugin != "batch_stats" else 0), result.validation.warnings
