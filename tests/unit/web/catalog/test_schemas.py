"""Tier 1 strictness regression tests for catalog response schemas.

The catalog API exposes plugin metadata — names, types, schemas — that
the frontend renders into configuration UI.  If a backend bug emitted
a wrong type (a ``bool`` where a ``str`` is expected, or an extra
undeclared field), a permissive ``BaseModel`` would silently forward
garbage to the UI.  These tests lock in the strict response contract.
"""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel, JsonValue, ValidationError, field_serializer

from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.catalog import schemas as catalog_schemas
from elspeth.web.catalog.schemas import (
    ConfigFieldSummary,
    PluginPolicyCapabilityGroup,
    PluginPolicyControlMode,
    PluginPolicyResponse,
    PluginPolicySelection,
    PluginSchemaInfo,
    PluginSecretRequirement,
    PluginSummary,
)
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions import interpretation_validation


@pytest.mark.parametrize("model_type", [PluginSummary, PluginSchemaInfo], ids=lambda model: model.__name__)
def test_plugin_hints_dump_as_objects_and_round_trip_in_json(model_type: type[PluginSummary] | type[PluginSchemaInfo]) -> None:
    catalog = create_catalog_service()
    if model_type is PluginSummary:
        model = next(item for item in catalog.list_transforms() if item.name == "llm")
    else:
        model = catalog.get_schema("transform", "llm")
    assert model.policy_capabilities
    assert any(hint.requires_tools for hint in model.composer_hints)
    dumped = model.model_dump(warnings="error")
    assert dumped["composer_hints"] == [hint.to_wire() for hint in model.composer_hints]
    _assert_json_round_trip(model)


def _assert_json_round_trip(model: BaseModel) -> None:
    restored = type(model).model_validate_json(model.model_dump_json(warnings="error"), strict=True)
    assert restored == model, f"{type(model).__name__} changed during JSON round trip"


def _assert_same_json_types(original: JsonValue, restored: JsonValue, context: str) -> None:
    assert type(restored) is type(original), context
    if type(original) is dict and type(restored) is dict:
        for key, value in original.items():
            _assert_same_json_types(value, restored[key], f"{context}.{key}")
    elif type(original) is list and type(restored) is list:
        for index, (value, result) in enumerate(zip(original, restored, strict=True)):
            _assert_same_json_types(value, result, f"{context}[{index}]")


def test_every_registered_plugin_knob_schema_is_json_exact() -> None:
    catalog = create_catalog_service()
    registered = [*catalog.list_sources(), *catalog.list_transforms(), *catalog.list_sinks()]
    assert registered
    for plugin in registered:
        knob_schema = catalog.get_schema(plugin.plugin_type, plugin.name).knob_schema
        restored = json.loads(json.dumps(knob_schema, allow_nan=False))
        context = (
            f"{plugin.plugin_type}:{plugin.name} knob schema changed during JSON round trip. "
            "Previous tuple defaults occurred in source:llm, transform:blob_fetch, transform:web_scrape and transform:llm."
        )
        assert restored == knob_schema, context
        _assert_same_json_types(knob_schema, restored, context)


def test_catalog_rejects_tuple_knob_default_at_construction() -> None:
    with pytest.raises(ValidationError, match="invalid-json-value") as exc_info:
        PluginSchemaInfo.model_validate(
            {
                "name": "example",
                "plugin_type": "transform",
                "description": "Knob validation control.",
                "json_schema": {},
                "knob_schema": {"fields": [{"name": "example", "default": ()}]},
            },
            strict=True,
        )
    (error,) = exc_info.value.errors()
    assert error["loc"][:2] == ("knob_schema", "fields")
    assert error["loc"][-1] == "default"


def _live_catalog_model_types() -> list[type[BaseModel]]:
    return sorted(
        {
            value
            for module in (catalog_schemas, interpretation_validation)
            for name, value in vars(module).items()
            if not name.startswith("_") and isinstance(value, type) and value is not BaseModel and issubclass(value, BaseModel)
        },
        key=lambda model: model.__name__,
    )


@pytest.fixture(scope="module")
def populated_catalog_models() -> dict[type[BaseModel], BaseModel]:
    catalog = create_catalog_service()
    summary = next(item for item in catalog.list_transforms() if item.name == "llm")
    schema = catalog.get_schema("source", "csv")
    assert any(hint.requires_tools for hint in summary.composer_hints)
    assert any(hint.requires_tools for hint in schema.composer_hints)
    capability_group = PluginPolicyCapabilityGroup(capability=PluginCapability.LLM, available_plugin_ids=("transform:llm",))
    selection = PluginPolicySelection(capability=PluginCapability.LLM, plugin_id="transform:llm")
    control = PluginPolicyControlMode(capability=PluginCapability.PROMPT_SHIELD, mode=ControlMode.RECOMMEND)
    return {
        ConfigFieldSummary: summary.config_fields[0],
        PluginSecretRequirement: PluginSecretRequirement(field="api_key", candidates=("LLM_API_KEY",)),
        PluginSummary: summary,
        PluginSchemaInfo: schema,
        PluginPolicyCapabilityGroup: capability_group,
        PluginPolicySelection: selection,
        PluginPolicyControlMode: control,
        PluginPolicyResponse: PluginPolicyResponse(
            principal_scope="user:alice",
            snapshot_fingerprint="snapshot",
            policy_hash="policy",
            available_plugin_ids=("transform:llm",),
            capability_groups=(capability_group,),
            selections=(selection,),
            control_modes=(control,),
        ),
    }


@pytest.mark.parametrize("model_type", _live_catalog_model_types(), ids=lambda model: model.__name__)
def test_owned_catalog_model_round_trips_json(
    model_type: type[BaseModel], populated_catalog_models: dict[type[BaseModel], BaseModel]
) -> None:
    model = populated_catalog_models[model_type]
    assert type(model) is model_type
    _assert_json_round_trip(model)


def test_json_round_trip_control_rejects_lossy_serializer() -> None:
    class LossyModel(BaseModel):
        hint: ComposerHint

        @field_serializer("hint")
        def _serialize_hint(self, hint: ComposerHint) -> dict[str, object]:
            return hint.to_wire() | {"requires_tools": []}

    model = LossyModel(hint=ComposerHint("Inspect the input.", frozenset({"inspect_source"})))
    with pytest.raises(AssertionError, match="LossyModel changed during JSON round trip"):
        _assert_json_round_trip(model)


class TestCatalogStrictCoercionRejected:
    def test_config_field_summary_rejects_string_bool_required(self) -> None:
        with pytest.raises(ValidationError):
            ConfigFieldSummary(name="api_key", type="string", required="true")  # type: ignore[arg-type]

    def test_config_field_summary_rejects_int_for_name(self) -> None:
        with pytest.raises(ValidationError):
            ConfigFieldSummary(name=42, type="string", required=False)  # type: ignore[arg-type]

    def test_plugin_summary_rejects_invalid_plugin_type(self) -> None:
        """plugin_type is a Literal — "plugin" must be rejected."""
        with pytest.raises(ValidationError):
            PluginSummary(
                name="csv",
                description="d",
                plugin_type="plugin",  # type: ignore[arg-type]
                config_fields=[],
            )

    def test_plugin_schema_info_rejects_invalid_plugin_type(self) -> None:
        with pytest.raises(ValidationError):
            PluginSchemaInfo(
                name="csv",
                plugin_type="pipeline",  # type: ignore[arg-type]
                description="d",
                json_schema={},
            )


class TestCatalogExtraFieldsRejected:
    def test_config_field_summary_rejects_extra(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            ConfigFieldSummary(
                name="api_key",
                type="string",
                required=True,
                sensitive=True,  # type: ignore[call-arg]
            )

    def test_plugin_summary_rejects_extra(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            PluginSummary(
                name="csv",
                description="d",
                plugin_type="source",
                config_fields=[],
                version="1.0",  # type: ignore[call-arg]
            )

    def test_plugin_schema_info_rejects_extra(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            PluginSchemaInfo(
                name="csv",
                plugin_type="source",
                description="d",
                json_schema={},
                deprecated=False,  # type: ignore[call-arg]
            )


class TestCatalogHappyPath:
    def test_config_field_summary_with_defaults(self) -> None:
        field = ConfigFieldSummary(name="api_key", type="string", required=True)
        assert field.description is None
        assert field.default is None

    def test_plugin_summary_accepts_any_kind(self) -> None:
        for kind in ("source", "transform", "sink"):
            resp = PluginSummary(
                name="p",
                description="d",
                plugin_type=kind,  # type: ignore[arg-type]
                config_fields=[],
            )
            assert resp.plugin_type == kind

    def test_plugin_schema_info_with_empty_schema(self) -> None:
        resp = PluginSchemaInfo(
            name="null",
            plugin_type="source",
            description="",
            json_schema={},
            knob_schema={"fields": []},
        )
        assert resp.json_schema == {}
        assert resp.knob_schema == {"fields": []}
