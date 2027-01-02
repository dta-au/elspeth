"""Keep tool-call values only where an owned schema declares them."""

from __future__ import annotations

import json
from collections.abc import Collection
from contextlib import suppress
from functools import cache
from types import MappingProxyType
from typing import Final, Literal, NamedTuple, cast, get_args

from pydantic import JsonValue, TypeAdapter, ValidationError

from elspeth.contracts.credential_material import (
    REDACTED_CREDENTIAL_TEXT,
    CredentialTraversalPolicy,
    exact_env_ref_names,
    find_credential_material,
)
from elspeth.contracts.literal_values import literal_values
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.secret_declarations import SECRET_CONFIG_FIELD_MARKER, PluginClass
from elspeth.web.composer.bounded_json import (
    JSON_MAX_DEPTH,
    JSON_MAX_ITEMS,
    JSON_MAX_TOTAL_UTF8_BYTES,
    DuplicateJsonObjectNameError,
    JsonBoundaryError,
    bounded_tool_arguments,
    require_bounded_depth,
    require_bounded_json_value,
)
from elspeth.web.composer.call_arguments import INVALID_TOOL_ARGUMENTS_REDACTION_STATUS, UNKNOWN_TOOL_REDACTION_STATUS
from elspeth.web.composer.capability_skill import PLANNER_TERMINAL_TOOL_NAME
from elspeth.web.composer.redaction import _InlineBlobModel, _SetPipelineSourceModel, safe_arg_error_class
from elspeth.web.composer.state import SOURCE_AUTHORING_KEY
from elspeth.web.composer.tool_argument_schemas import ENVELOPE_KEY, ENVELOPE_TOOL, ToolArgumentSchema, enveloped, tool_argument_schema
from elspeth.web.composer.tool_offer import TOOL_NOT_OFFERED_CODE
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    InterpretationRequirement,
    PlannerReview,
    PromptPart,
    SourceAuthoringMetadata,
)


class _SchemaNode(NamedTuple):
    """A schema and the document that resolves its local references."""

    schema: ToolArgumentSchema
    root: ToolArgumentSchema


type _SecretOptionLiteral = tuple[str, JsonValue]
type _CallProjection = tuple[JsonValue, frozenset[str]]
type _Component = Literal["source", "transform", "sink", "pipeline"]
type _PluginComponent = Literal["source", "transform", "sink"]
_PLUGIN_COMPONENTS: Final = frozenset(literal_values(_PluginComponent))

_COMPONENT_OF_TOOL: Final = MappingProxyType(
    {
        "set_source": "source",
        "set_source_from_blob": "source",
        "set_source_from_blobs": "source",
        "patch_source_options": "source",
        "upsert_node": "transform",
        "splice_transform": "transform",
        "patch_node_options": "transform",
        "set_output": "sink",
        "patch_output_options": "sink",
    }
)
_COMPONENT_OF_GROUP: Final = MappingProxyType({"source": "source", "sources": "source", "nodes": "transform", "outputs": "sink"})
_FILE_MARKER_KEYS: Final = frozenset({"blob_ref", "mode", "sha256"})
_FILE_MARKER: Final = _SchemaNode(
    {"properties": {name: {"type": "string"} for name in _FILE_MARKER_KEYS}},
    {},
)
_INLINE_BLOB_KEY: Final = next(
    name for name, field in _SetPipelineSourceModel.model_fields.items() if _InlineBlobModel in get_args(field.annotation)
)
type _ScalarAdapter = TypeAdapter[int] | TypeAdapter[float] | TypeAdapter[bool]
_SCALAR_ADAPTERS: Final[MappingProxyType[str, _ScalarAdapter]] = MappingProxyType(
    {"integer": TypeAdapter(int), "number": TypeAdapter(float), "boolean": TypeAdapter(bool)}
)


@cache
def _plugin_schemas(component: _PluginComponent) -> MappingProxyType[str, tuple[ToolArgumentSchema, ...]]:
    manager = get_shared_plugin_manager()
    registry = {
        "source": manager.get_sources,
        "transform": manager.get_transforms,
        "sink": manager.get_sinks,
    }
    plugins = cast(Collection[PluginClass], registry[component]())
    schemas: dict[str, tuple[ToolArgumentSchema, ...]] = {}
    for plugin in plugins:
        alias_schema = cast(ToolArgumentSchema, plugin.get_config_schema())
        model = plugin.get_config_model()
        name_schema = None if model is None else cast(ToolArgumentSchema, model.model_json_schema(by_alias=False))
        schemas[plugin.name] = (alias_schema,) if name_schema is None or name_schema == alias_schema else (alias_schema, name_schema)
    return MappingProxyType(schemas)


@cache
def _authoring_options() -> _SchemaNode:
    text: ToolArgumentSchema = {"type": "string"}
    properties: dict[str, JsonValue] = {"profile": text, "description": text, "blob_ref": text, "mode": text}
    definitions: dict[str, JsonValue] = {}
    for name, kind in (
        (INTERPRETATION_REQUIREMENTS_KEY, list[InterpretationRequirement | PlannerReview]),
        (PROMPT_TEMPLATE_PARTS_KEY, list[PromptPart]),
        (SOURCE_AUTHORING_KEY, SourceAuthoringMetadata),
    ):
        field_schema = cast(ToolArgumentSchema, TypeAdapter(kind).json_schema(ref_template="#/$defs/{model}"))
        field_definitions = field_schema.pop("$defs", {})
        if type(field_definitions) is dict:
            definitions.update(field_definitions)
        properties[name] = field_schema
    schema: ToolArgumentSchema = {"type": "object", "properties": properties}
    if definitions:
        schema["$defs"] = definitions
    return _SchemaNode(schema, schema)


@cache
def _inline_blob_option() -> _SchemaNode:
    blob = cast(ToolArgumentSchema, TypeAdapter(_InlineBlobModel).json_schema(ref_template="#/$defs/{model}"))
    definitions = blob.pop("$defs", None)
    schema: ToolArgumentSchema = {
        "type": "object",
        "properties": {_INLINE_BLOB_KEY: blob},
        "required": [_INLINE_BLOB_KEY],
        "additionalProperties": False,
    }
    if definitions is not None:
        schema["$defs"] = definitions
    return _SchemaNode(schema, schema)


def _alternatives(nodes: list[_SchemaNode], depth: int = 0) -> list[_SchemaNode]:
    if depth > JSON_MAX_DEPTH:
        raise JsonBoundaryError("tool argument schema exceeds the JSON depth limit")
    found: list[_SchemaNode] = []
    for node in nodes:
        schema, root = node
        reference = schema.get("$ref")
        if type(reference) is str:
            definitions = root.get("$defs")
            if type(definitions) is dict:
                target = definitions.get(reference.removeprefix("#/$defs/"))
                if type(target) is dict:
                    found.extend(_alternatives([_SchemaNode(target, root)], depth + 1))
        branches: list[_SchemaNode] = []
        for keyword in ("anyOf", "oneOf", "allOf"):
            values = schema.get(keyword)
            if type(values) is list:
                branches.extend(_SchemaNode(branch, root) for branch in values if type(branch) is dict)
        found.extend((node, *_alternatives(branches, depth + 1)))
    return found


def _kind_only(value: JsonValue, reasons: set[str]) -> JsonValue:
    if type(value) is dict:
        return {name: _kind_only(child, reasons) for name, child in value.items()}
    if type(value) is list:
        return [_kind_only(item, reasons) for item in value]
    if value is None or type(value) is bool:
        return value
    reasons.add("unsupported")
    return f"<{'text' if type(value) is str else 'number'} filtered: unsupported at an undeclared place>"


def _holds_reference(value: JsonValue) -> bool:
    policy = CredentialTraversalPolicy(
        declared_credential_paths=(("value",),),
        env_ref_names=exact_env_ref_names(value),
        max_string_bytes=JSON_MAX_TOTAL_UTF8_BYTES,
    )
    return find_credential_material({"value": value}, policy) is None


def _schema_types(schema: ToolArgumentSchema) -> tuple[str, ...]:
    kind = schema.get("type")
    if kind is None:
        return () if {"$ref", "anyOf", "oneOf", "allOf", "properties"} & schema.keys() else ("any",)
    if type(kind) is list:
        return tuple(item for item in kind if type(item) is str)
    return (kind,) if type(kind) is str else ()


def _admits_scalar(value: JsonValue, schema: ToolArgumentSchema) -> bool:
    kinds = _schema_types(schema)
    converted: list[int | float | bool] = []
    for kind in kinds:
        if (adapter := _SCALAR_ADAPTERS.get(kind)) is not None:
            with suppress(ValidationError):
                converted.append(adapter.validate_python(value))
    candidates = (value, *(() if type(value) is str else converted))
    raw_choices = schema.get("enum")
    choices: tuple[JsonValue, ...]
    if "const" in schema:
        choices = (schema["const"],)
    elif type(raw_choices) is list:
        choices = tuple(raw_choices)
    else:
        choices = ()
    if choices:
        return any(type(candidate) is type(choice) and candidate == choice for choice in choices for candidate in candidates)
    if "any" in kinds:
        return True
    if type(value) in (str, bool, int, float):
        if type(value) is str and "string" in kinds:
            return True
        return bool(converted)
    return value is None and "null" in kinds


def _option_nodes(component: _Component, call: dict[str, JsonValue], places: list[_SchemaNode]) -> list[_SchemaNode]:
    if component == "pipeline":
        return [_authoring_options()]
    schemas = _plugin_schemas(component)
    plugin = call.get("plugin")
    if plugin is None:
        requires_plugin = any(type(required := schema.get("required")) is list and "plugin" in required for schema, _root in places)
        chosen = [] if requires_plugin else [schema for alternatives in schemas.values() for schema in alternatives]
    else:
        chosen = list(schemas[plugin]) if type(plugin) is str and plugin in schemas else []
    return [*(_SchemaNode(schema, schema) for schema in chosen), _authoring_options()]


def _view(
    value: JsonValue,
    nodes: list[_SchemaNode],
    component: _Component | None,
    reasons: set[str],
    literals: list[_SecretOptionLiteral],
) -> JsonValue:
    places = _alternatives(nodes)
    if type(value) is dict:
        if component is None and any("string" in _schema_types(schema) for schema, _ in places):
            if set(value) == _FILE_MARKER_KEYS:
                places = [_FILE_MARKER]
            elif set(value) == {_INLINE_BLOB_KEY}:
                places = [_inline_blob_option()]
        secret_children = {
            name
            for schema, _ in places
            if type(marked := schema.get(SECRET_CONFIG_FIELD_MARKER)) is list
            for name in marked
            if type(name) is str
        }
        kept: dict[str, JsonValue] = {}
        for name, child in value.items():
            named: list[_SchemaNode] = []
            declared = False
            for schema, root in places:
                properties = schema.get("properties")
                child_schema = properties.get(name) if type(properties) is dict else None
                if type(child_schema) is dict:
                    named.append(_SchemaNode(child_schema, root))
                    declared = True
            if not named and not secret_children:
                for schema, root in places:
                    extra = schema.get("additionalProperties")
                    if extra is True:
                        if component is None:
                            kept[name] = child
                            break
                        named.append(_SchemaNode({}, root))
                    elif type(extra) is dict:
                        named.append(_SchemaNode(extra, root))
                if name in kept:
                    continue
            if name in secret_children or any(schema.get(SECRET_CONFIG_FIELD_MARKER) is True for schema, _ in named):
                if _holds_reference(child):
                    kept[name] = child
                else:
                    kept[name] = REDACTED_CREDENTIAL_TEXT
                    reasons.add("credential_field")
                    literals.append((name, child))
            elif not named:
                kept[name] = _kind_only(child, reasons)
            elif component in _PLUGIN_COMPONENTS and all(
                schema.get("type") == "object"
                and not {"properties", "anyOf", "oneOf"} & schema.keys()
                and type(schema.get("additionalProperties")) is not dict
                for schema, _ in named
            ):
                kept[name] = (
                    _view(child, _option_nodes(component, value, places), None, reasons, literals)
                    if type(child) is dict
                    else _kind_only(child, reasons)
                )
            else:
                next_component = cast(_Component | None, _COMPONENT_OF_GROUP.get(name, component)) if declared else component
                kept[name] = _view(child, named, next_component, reasons, literals)
        return kept
    if type(value) is list:
        items: list[_SchemaNode] = []
        for schema, root in places:
            item = schema.get("items")
            if type(item) is dict:
                items.append(_SchemaNode(item, root))
        if items:
            return [_view(item, items, component, reasons, literals) for item in value]
    elif any(_admits_scalar(value, schema) for schema, _ in places):
        return value
    return _kind_only(value, reasons)


def _project(tool_name: str, arguments: JsonValue, literals: list[_SecretOptionLiteral]) -> _CallProjection:
    reasons: set[str] = set()
    schema = tool_argument_schema(tool_name)
    if schema is None:
        return _kind_only(arguments, reasons), frozenset(reasons)
    if tool_name == ENVELOPE_TOOL and type(arguments) is dict and set(arguments) == {ENVELOPE_KEY}:
        schema = enveloped(schema)
    pipeline = tool_name in {ENVELOPE_TOOL, PLANNER_TERMINAL_TOOL_NAME}
    component: _Component | None = "pipeline" if pipeline else cast(_Component | None, _COMPONENT_OF_TOOL.get(tool_name))
    kept = _view(arguments, [_SchemaNode(schema, schema)], component, reasons, literals)
    return kept, frozenset(reasons)


def _is_value_free_argument_form(arguments: JsonValue) -> bool:
    """Recognize owned replacement forms by their closed value signatures."""
    if type(arguments) is not dict:
        return False
    values = tuple(arguments.values())
    if len(values) == 1:
        return values[0] is True or (type(values[0]) is str and values[0] in {UNKNOWN_TOOL_REDACTION_STATUS, TOOL_NOT_OFFERED_CODE})
    if INVALID_TOOL_ARGUMENTS_REDACTION_STATUS in values and len(values) in (2, 3):
        remaining = list(values)
        remaining.remove(INVALID_TOOL_ARGUMENTS_REDACTION_STATUS)
        classes = [value for value in remaining if value is None or (type(value) is str and safe_arg_error_class(value) == value)]
        counts = [value for value in remaining if type(value) is int and 0 <= value <= JSON_MAX_ITEMS]
        return len(classes) == 1 and len(counts) == len(values) - 2
    return (
        len(values) == 2
        and any(value is True for value in values)
        and any(type(value) is int and 0 <= value <= JSON_MAX_ITEMS for value in values)
    )


def recorded_call(tool_name: str, arguments: JsonValue) -> _CallProjection:
    """Return what a record may keep and the closed reasons for any reduction."""
    require_bounded_json_value(arguments, label="recorded tool-call arguments")
    if _is_value_free_argument_form(arguments):
        return arguments, frozenset()
    return _project(tool_name, arguments, [])


type RecordedCallGap = Literal["duplicate_keys", "malformed_json"]


class RecordedText(NamedTuple):
    """The text a record may keep, or a value-free reason for its absence."""

    text: str | None
    gap: RecordedCallGap | None = None


def recorded_call_text(tool_name: str, text: str) -> RecordedText:
    """Judge received model text without raising for any model-authored value."""
    try:
        arguments = bounded_tool_arguments(text, label="recorded tool-call arguments")
    except DuplicateJsonObjectNameError:
        return RecordedText(None, "duplicate_keys")
    except (TypeError, ValueError):
        return RecordedText(None, "malformed_json")
    kept, reasons = recorded_call(tool_name, arguments)
    return RecordedText(json.dumps(kept, ensure_ascii=False) if reasons else text)


def secret_option_literals(tool_name: str, arguments: JsonValue) -> tuple[_SecretOptionLiteral, ...]:
    """Return literals at declared secret options without judging JSON scalars."""
    require_bounded_depth(arguments, label="tool-call arguments")
    literals: list[_SecretOptionLiteral] = []
    _project(tool_name, arguments, literals)
    return tuple(literals)
