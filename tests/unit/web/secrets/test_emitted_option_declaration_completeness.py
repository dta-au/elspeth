"""Every mapping-typed plugin option is classified: declared as emitted to output, or exempt with a reason.

WHY THIS FILE EXISTS
--------------------
Secret placement refuses a secret reference inside an option whose value is
written to output, and the settings loader refuses a host ``${VAR}`` there. Both
read one authority: ``EmittedToOutput`` declarations on the plugin's config
model, plus a transform's ``output_naming_config_keys``. This gate keeps that
authority complete: a mapping-typed option on any registered plugin fails here
until it is either declared or listed below with the reason its value never
reaches output.

SCOPE
-----
Top-level options whose annotation admits a mapping (``dict``, ``Mapping`` or
``Any``) on each registered plugin's config model, read from the live plugin
registry. Scalar options are judged by placement's own credential-field rule.
"""

from __future__ import annotations

import typing
from collections.abc import Mapping
from typing import Any, get_args, get_origin

import pytest
from pydantic import BaseModel

from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.secrets.ref_policy import emitted_option_names_for_secret_placement

# (component type, plugin, option) -> why the option's value never reaches output.
NOT_EMITTED_MAPPING_OPTIONS: dict[tuple[str, str, str], str] = {
    ("source", "power_automate", "query"): "request query parameters sent to the flow endpoint; not written into rows",
    ("transform", "azure_content_understanding", "model_deployments"): "model-to-deployment selectors for the analyzer request",
    ("transform", "file_inject", "files"): "entry name to uploaded-file reference; the content comes from the blob, not the option value",
    ("transform", "llm", "queries"): "typed per-query definitions; their fields are judged by placement's credential-field rule",
    ("transform", "reference_join", "tables"): "typed reference tables whose own emitted fields carry nested declarations",
    ("transform", "truncate", "fields"): "field-name to maximum-length selectors",
    ("transform", "web_scrape", "query"): "request query parameters sent to the fetched site",
    ("transform", "web_scrape", "query_fields"): "row-field selectors for request query parameters",
    ("transform", "web_scrape", "headers"): "request headers sent to the fetched site, where a credential header is the intended use",
    ("transform", "web_scrape", "header_fields"): "row-field selectors for request headers",
    ("sink", "dataverse", "lookups"): "lookup bindings naming the target entity and field",
}


def _admits_mapping(annotation: object) -> bool:
    if annotation is Any or annotation in (dict, Mapping):
        return True
    origin = get_origin(annotation)
    if origin in (dict, Mapping):
        return True
    if origin is typing.Annotated:
        return _admits_mapping(get_args(annotation)[0])
    return origin is not None and any(_admits_mapping(argument) for argument in get_args(annotation))


def _mapping_options() -> dict[tuple[str, str, str], bool]:
    """Every mapping-typed option of every registered plugin, and whether it is declared as emitted."""
    manager = get_shared_plugin_manager()
    found: dict[tuple[str, str, str], bool] = {}
    for component_type, plugins in (
        ("source", manager.get_sources()),
        ("transform", manager.get_transforms()),
        ("sink", manager.get_sinks()),
    ):
        for plugin in plugins:
            model = plugin.get_config_model()
            if model is None:
                continue
            assert issubclass(model, BaseModel), f"{component_type}/{plugin.name}: config model is not a pydantic model"
            declared = emitted_option_names_for_secret_placement(component_type, plugin.name)
            for option, field in model.model_fields.items():
                if _admits_mapping(field.annotation):
                    found[(component_type, plugin.name, option)] = option in declared
    return found


def test_the_census_sees_declared_and_undeclared_mapping_options() -> None:
    options = _mapping_options()
    # Known positives on both sides: a declared field_mapping, and an exempt query.
    assert options[("source", "csv", "field_mapping")] is True
    assert options[("source", "power_automate", "query")] is False


@pytest.mark.parametrize(("component_type", "plugin"), [("transform", "llm"), ("source", "llm")])
def test_llm_lookup_is_declared_emitted_to_output(component_type: str, plugin: str) -> None:
    assert _mapping_options()[(component_type, plugin, "lookup")] is True


def test_every_mapping_option_is_declared_or_exempt_with_a_reason() -> None:
    unclassified = sorted(key for key, declared in _mapping_options().items() if not declared and key not in NOT_EMITTED_MAPPING_OPTIONS)
    assert unclassified == []


def test_no_exemption_is_stale() -> None:
    options = _mapping_options()
    stale = sorted(key for key in NOT_EMITTED_MAPPING_OPTIONS if key not in options or options[key])
    assert stale == []


def test_the_census_treats_wrapped_mappings_as_mappings() -> None:
    assert _admits_mapping(dict[str, int] | None)
    assert _admits_mapping(typing.Annotated[dict[str, Any] | None, "marker"])
    assert _admits_mapping(list[str] | dict[str, str])
    assert not _admits_mapping(str | None)
    assert not _admits_mapping(list[str])
