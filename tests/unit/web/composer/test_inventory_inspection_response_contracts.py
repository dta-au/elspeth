"""Selected inventory/inspection admission and baseline producer wire witnesses."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, NoneType
from typing import Any, get_type_hints
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from pydantic import BaseModel, JsonValue
from sqlalchemy import Engine

from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.schemas import ConfigFieldSummary, PluginSummary
from elspeth.web.catalog.service import CatalogServiceImpl
from elspeth.web.composer._response_json import encode_response_json, parse_frozen_response_json, parse_response_json
from elspeth.web.composer.discovery_cache import pydantic_default
from elspeth.web.composer.inventory_response_contracts import PLUGIN_INVENTORY_RESPONSE_CONTRACT
from elspeth.web.composer.source_inspection import (
    SOURCE_INSPECTION_RESPONSE_CONTRACT,
    UNBOUND_CSV_LABEL_WARNING,
    FieldNameMappingWire,
    InferredTypesWire,
    SourceIdentityWire,
    SourceInspectionAnswer,
    SourceInspectionWire,
    SourceKind,
    facts_to_dict,
    inspect_blob_content,
)
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import sources, transforms
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_tool_calls import call_declared_tool

# Actual handler captures from clean a6c58c68fe99c726805937f297a156af8f2cd3ef; the inventory capture was
# re-measured when list rows stopped carrying composer_hints (only that key left the witness).
# JSON spacing, escaping, object order and array order are part of this witness.
_GOLDEN_INVENTORY = r"""{"available": [{"name": "example", "description": "Example \u00e9", "plugin_type": "source", "config_fields": [{"name": "options", "type": "object", "required": false, "description": null, "default": {"z": [null, true, 1, 1.5], "a": "\u00e9"}}], "usage_when_to_use": null, "usage_when_not_to_use": null, "example_use": null, "capability_tags": [], "aggregation_output_modes": [], "web_config_authority": "user_configurable", "policy_capabilities": [], "audit_characteristics": [], "secret_requirements": []}], "prohibited": [{"name": "example", "reason": "plugin_not_allowed_on_web", "explanation": "the plugin is installed and authorized for this deployment's runtime but prohibited on the web authoring surface by security policy"}]}"""
_INSPECTION_CONTENT = b"z,a\n1,true\n"
_INSPECTION_BLOB_ID = "00000000-0000-0000-0000-000000000001"


def _inspection_wire() -> SourceInspectionWire:
    facts = inspect_blob_content(
        content=_INSPECTION_CONTENT,
        filename="data.csv",
        mime_type="text/csv",
        blob_id=UUID(_INSPECTION_BLOB_ID),
        content_hash=hashlib.sha256(_INSPECTION_CONTENT).hexdigest(),
        total_size_bytes=11,
    )
    facts = replace(facts, warnings=(*facts.warnings, UNBOUND_CSV_LABEL_WARNING))
    return SOURCE_INSPECTION_RESPONSE_CONTRACT.encode(SourceInspectionAnswer(facts, observed_column_count=2, url_candidate_count=0))


def _state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _context(catalog: MagicMock) -> ToolContext:
    return ToolContext(catalog=catalog, plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot))


# list_transforms is the selection index; test_transform_inventory_index.py pins its bytes.
@pytest.mark.parametrize("tool,kind", [("list_sources", "source"), ("list_sinks", "sink")])
def test_inventory_real_handlers_preserve_baseline_bytes(tool: str, kind: str) -> None:
    catalog = MagicMock(spec=PolicyCatalogView)
    mutable_values: list[JsonValue] = [None, True, 1, 1.5]
    summary = PluginSummary.model_validate(
        {
            "name": "example",
            "description": "Example é",
            "plugin_type": kind,
            "config_fields": [ConfigFieldSummary(name="options", type="object", required=False, default={"z": mutable_values, "a": "é"})],
        }
    )
    catalog.list_sources.return_value = catalog.list_transforms.return_value = catalog.list_sinks.return_value = [summary]
    catalog.list_prohibited_sources.return_value = catalog.list_prohibited_transforms.return_value = (
        catalog.list_prohibited_sinks.return_value
    ) = [summary]
    declarations = {
        "list_sources": sources._LIST_SOURCES_DECLARATION,
        "list_sinks": transforms._LIST_SINKS_DECLARATION,
    }
    declaration = declarations[tool]
    assert declaration.response_contract is PLUGIN_INVENTORY_RESPONSE_CONTRACT
    result = call_declared_tool(tool, {}, _state(), _context(catalog))
    assert result.success
    admitted = PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(result.data)
    expected = _GOLDEN_INVENTORY.replace('"plugin_type": "source"', f'"plugin_type": "{kind}"')
    assert json.dumps(admitted.to_wire()) == expected
    assert json.dumps(admitted.readmit(PLUGIN_INVENTORY_RESPONSE_CONTRACT).to_wire()) == expected
    mutable_values.append("later mutation")
    assert json.dumps(admitted.to_wire()) == expected


def test_inspection_real_handler_preserves_baseline_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blob = {
        "id": _INSPECTION_BLOB_ID,
        "status": "ready",
        "storage_path": str(tmp_path / "data.csv"),
        "filename": "data.csv",
        "mime_type": "text/csv",
        "content_hash": hashlib.sha256(_INSPECTION_CONTENT).hexdigest(),
        "size_bytes": 11,
    }
    monkeypatch.setattr(sources, "_locked_read_ready_blob", lambda *args, **kwargs: (blob, _INSPECTION_CONTENT))
    context = ToolContext(
        catalog=MagicMock(spec=PolicyCatalogView),
        plugin_snapshot=MagicMock(spec=PluginAvailabilitySnapshot),
        session_engine=MagicMock(spec=Engine),
        session_id="00000000-0000-0000-0000-000000000002",
    )
    result = call_declared_tool("inspect_source", {"blob_id": _INSPECTION_BLOB_ID}, _state(), context)
    assert result.success
    assert sources._INSPECT_SOURCE_DECLARATION.response_contract is SOURCE_INSPECTION_RESPONSE_CONTRACT
    admitted = SOURCE_INSPECTION_RESPONSE_CONTRACT.admit(result.data)
    wire = admitted.to_wire()
    assert get_type_hints(SOURCE_INSPECTION_RESPONSE_CONTRACT.encode)["return"] is SourceInspectionWire
    assert list(SourceInspectionWire.__annotations__) == list(wire)
    assert get_type_hints(SourceInspectionWire) == {
        "source_kind": SourceKind,
        "redacted_identity": SourceIdentityWire,
        "byte_range_inspected": list[int],
        "sample_row_count": int,
        "observed_headers": list[str] | None,
        "inferred_types": InferredTypesWire,
        "url_candidates": NoneType,
        "warnings": list[str],
        "runtime_headers": list[str] | None,
        "field_name_mapping": FieldNameMappingWire,
        "observed_column_count": int | None,
        "url_candidate_count": int | None,
    }
    assert list(SourceIdentityWire.__annotations__) == list(wire["redacted_identity"])
    assert set(get_type_hints(SourceIdentityWire).values()) == {str}
    assert resolve_payload_schema_key_sets(SourceIdentityWire) == (
        {"filename", "mime_type", "byte_size"},
        {"blob_id", "content_hash_prefix"},
    )
    expected = _inspection_wire()
    assert json.dumps(admitted.to_wire()) == json.dumps(expected)
    assert json.dumps(admitted.readmit(SOURCE_INSPECTION_RESPONSE_CONTRACT).to_wire()) == json.dumps(expected)


@pytest.mark.parametrize(
    "mutation", ["extra_root", "extra_config", "bad_required", "bad_default", "bad_capability", "bad_secret", "bad_reason"]
)
def test_inventory_nested_producer_corruption_is_not_an_argument_error(mutation: str) -> None:
    raw = json.loads(_GOLDEN_INVENTORY)
    plugin = raw["available"][0]
    if mutation == "extra_root":
        raw["private"] = "secret"
    elif mutation == "extra_config":
        plugin["config_fields"][0]["private"] = "secret"
    elif mutation == "bad_required":
        plugin["config_fields"][0]["required"] = 1
    elif mutation == "bad_default":
        plugin["config_fields"][0]["default"] = object()
    elif mutation == "bad_capability":
        plugin["policy_capabilities"] = [{"capability": "invented", "control_role": None, "blocks_positive_detection": False}]
    elif mutation == "bad_secret":
        plugin["secret_requirements"] = [{"field": "token", "candidates": [1]}]
    else:
        raw["prohibited"][0]["reason"] = "private invented reason"
    with pytest.raises(FrameworkBugError) as error:
        PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(raw)
    assert "secret" not in str(error.value) and "private" not in str(error.value)


@pytest.mark.parametrize(
    "mutation",
    [
        "extra_root",
        "extra_identity",
        "missing_identity",
        "numeric_size",
        "inferred_type",
        "bool_range",
        "warnings_string",
        "mapping_label",
        "runtime_header",
        "mapping_type",
    ],
)
def test_inspection_closed_records_reject_corruption(mutation: str) -> None:
    raw = _inspection_wire()
    if mutation == "extra_root":
        raw["private"] = "secret"
    elif mutation == "extra_identity":
        raw["redacted_identity"]["storage_path"] = "secret"
    elif mutation == "missing_identity":
        del raw["redacted_identity"]["filename"]
    elif mutation == "numeric_size":
        raw["redacted_identity"]["byte_size"] = 11
    elif mutation == "inferred_type":
        raw["inferred_types"]["z"] = "object"
    elif mutation == "bool_range":
        raw["byte_range_inspected"] = [False, 11]
    elif mutation == "mapping_label":
        raw["field_name_mapping"] = {"private": "z", "a": "a"}
    elif mutation == "runtime_header":
        raw["runtime_headers"] = ["private", "a"]
    elif mutation == "mapping_type":
        raw["field_name_mapping"] = {"z": 1, "a": "a"}
    else:
        raw["warnings"] = "secret"
    with pytest.raises(FrameworkBugError) as error:
        SOURCE_INSPECTION_RESPONSE_CONTRACT.admit(raw)
    assert str(error.value) == "Source inspection producer returned malformed data"


def test_inspection_optional_identity_and_null_collections_preserved() -> None:
    facts = inspect_blob_content(content=b"hello", filename="data.txt", mime_type="text/plain")
    answer = SourceInspectionAnswer(facts, observed_column_count=None, url_candidate_count=0)
    expected = facts_to_dict(facts) | {"observed_column_count": None, "url_candidates": None, "url_candidate_count": 0}
    admitted = SOURCE_INSPECTION_RESPONSE_CONTRACT.admit(answer)
    assert admitted.to_wire() == expected
    assert admitted.readmit(SOURCE_INSPECTION_RESPONSE_CONTRACT).to_wire() == expected


def test_inventory_empty_and_frozen_input() -> None:
    value = MappingProxyType({"available": (), "prohibited": ()})
    admitted = PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(value)
    assert admitted.to_wire() == {"available": [], "prohibited": []}


def test_actual_builtin_catalog_summaries_have_closed_inventory_contract() -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    catalog = CatalogServiceImpl(manager)
    for summaries in (catalog.list_sources(), catalog.list_transforms(), catalog.list_sinks()):
        assert summaries
        raw = {"available": summaries, "prohibited": []}
        actual = PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(raw).to_wire()
        expected = json.loads(json.dumps(raw, default=pydantic_default))
        for row in expected["available"]:
            del row["composer_hints"]
        assert json.dumps(actual) == json.dumps(expected)
        expected["available"][0]["composer_hints"] = []
        with pytest.raises(FrameworkBugError):
            PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(expected)


def test_corrupt_catalog_item_from_actual_handler_fails_closed() -> None:
    summary = PluginSummary(name="example", description="Example", plugin_type="source", config_fields=[])
    corrupted_fields: dict[str, Any] = {"name": "field", "type": "string", "required": "private"}
    summary.config_fields = [ConfigFieldSummary.model_construct(**corrupted_fields)]
    catalog = MagicMock(spec=PolicyCatalogView)
    catalog.list_sources.return_value = [summary]
    catalog.list_prohibited_sources.return_value = []
    result = call_declared_tool("list_sources", {}, _state(), _context(catalog))
    with pytest.raises(FrameworkBugError, match="Plugin inventory producer returned malformed data"):
        PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(result.data)


def test_nominal_cached_values_are_rechecked() -> None:
    inventory = PLUGIN_INVENTORY_RESPONSE_CONTRACT.parse(json.loads(_GOLDEN_INVENTORY))
    corrupted = replace(inventory, available=(replace(inventory.available[0], plugin_type="invented"),))
    with pytest.raises(FrameworkBugError):
        PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(corrupted)
    facts = inspect_blob_content(content=b"hello", filename="data.txt", mime_type="text/plain")
    corrupted_facts = replace(facts, redacted_identity={**facts.redacted_identity, "storage_path": "private"})
    with pytest.raises(FrameworkBugError, match="Source inspection producer returned malformed data"):
        SOURCE_INSPECTION_RESPONSE_CONTRACT.admit(corrupted_facts)


def test_owned_cache_containers_cannot_be_repaired_from_mutable_shapes() -> None:
    inventory = PLUGIN_INVENTORY_RESPONSE_CONTRACT.parse(json.loads(_GOLDEN_INVENTORY))
    root_corruption: dict[str, Any] = {"available": list(inventory.available)}
    root_item_corruption: dict[str, Any] = {"available": tuple(json.loads(_GOLDEN_INVENTORY)["available"])}
    nested_corruption: dict[str, Any] = {"config_fields": list(inventory.available[0].config_fields)}
    nested_item_corruption: dict[str, Any] = {"config_fields": tuple(json.loads(_GOLDEN_INVENTORY)["available"][0]["config_fields"])}
    default_corruption: dict[str, Any] = {"default": {"nested": []}}
    bad_default = replace(inventory.available[0].config_fields[0], **default_corruption)
    capability_corruption: dict[str, Any] = {"capability": "llm"}
    bad_capability = CapabilityDeclaration(**capability_corruption)
    corruptions = (
        replace(inventory, **root_corruption),
        replace(inventory, **root_item_corruption),
        replace(inventory, available=(replace(inventory.available[0], **nested_corruption),)),
        replace(inventory, available=(replace(inventory.available[0], **nested_item_corruption),)),
        replace(inventory, available=(replace(inventory.available[0], config_fields=(bad_default,)),)),
        replace(inventory, available=(replace(inventory.available[0], policy_capabilities=(bad_capability,)),)),
    )
    for corrupted in corruptions:
        with pytest.raises(FrameworkBugError):
            PLUGIN_INVENTORY_RESPONSE_CONTRACT.admit(corrupted)
    facts = inspect_blob_content(content=b"hello", filename="data.txt", mime_type="text/plain")
    facts_corruption: dict[str, Any] = {"warnings": ["mutable"]}
    with pytest.raises(FrameworkBugError):
        SOURCE_INSPECTION_RESPONSE_CONTRACT.admit(replace(facts, **facts_corruption))


@pytest.mark.parametrize("contract", [PLUGIN_INVENTORY_RESPONSE_CONTRACT, SOURCE_INSPECTION_RESPONSE_CONTRACT])
def test_impostor_model_or_serializer_is_not_admitted(contract) -> None:
    class Impostor(BaseModel):
        available: tuple[str, ...] = ()
        prohibited: tuple[str, ...] = ()

    class Serializer:
        def to_dict(self):
            return {"available": [], "prohibited": []}

    for value in (Impostor(), Serializer()):
        with pytest.raises(FrameworkBugError):
            contract.admit(value)


@pytest.mark.parametrize("value", [float("inf"), float("nan"), b"bytes", {1: "value"}, object()])
def test_dynamic_json_leaf_refuses_non_json(value) -> None:
    with pytest.raises(FrameworkBugError):
        parse_response_json(value, label="Discovery response")


def test_dynamic_json_alias_isolation_and_fresh_encoding() -> None:
    mutable_values: list[JsonValue] = [None, True, 1, 1.5]
    raw = {"z": mutable_values, "a": "é"}
    parsed = parse_response_json(raw, label="Discovery response")
    wire = encode_response_json(parsed)
    mutable_values.append("private mutation")
    assert encode_response_json(parsed) == wire
    assert deep_thaw(parsed) == wire


def test_dynamic_json_cycles_fail_with_safe_framework_error() -> None:
    backing: dict[str, Any] = {}
    frozen_cycle = MappingProxyType(backing)
    backing["self"] = frozen_cycle
    for parser in (parse_response_json, parse_frozen_response_json):
        with pytest.raises(FrameworkBugError, match=r"^Discovery response JSON nesting is invalid$"):
            parser(frozen_cycle, label="Discovery response")
