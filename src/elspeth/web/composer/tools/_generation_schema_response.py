"""Nominal canonical response for get_plugin_schema, before projection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Final, TypedDict, cast

from pydantic import JsonValue

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.open_mappings import JsonSchemaNode
from elspeth.contracts.plugin_assistance import ComposerHint, ComposerHintWire, admit_composer_hint
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, ControlRole, PluginCapability, WebConfigAuthority
from elspeth.web.catalog.schemas import AggregationOutputMode, PluginKind, PluginSchemaInfo, PluginSecretRequirement
from elspeth.web.composer._schema_response_grammar import (
    JSONSchemaSnapshot,
    KnobSchemaSnapshot,
    parse_json_schema,
    parse_knob_schema,
    readmit_json_schema,
    readmit_knob_schema,
)
from elspeth.web.composer.inventory_response_contracts import PolicyCapabilityWire
from elspeth.web.composer.response_contracts import AdmittedResponse, ResponseContract

PLUGIN_SCHEMA_PROMISED_FIELDS: Final = (
    "json_schema",
    "knob_schema",
    "composer_hints",
    "aggregation_output_modes",
    "usage_when_not_to_use",
    "web_config_authority",
    "secret_requirements",
)


@dataclass(frozen=True, slots=True)
class SchemaSecretRequirement:
    field: str
    candidates: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.field) is not str:
            raise TypeError("field must be a string")
        if type(self.candidates) is not tuple or any(type(candidate) is not str for candidate in self.candidates):
            raise TypeError("candidates must be a tuple of strings")

    def to_wire(self) -> SchemaSecretRequirementWire:
        return {"field": self.field, "candidates": list(self.candidates)}


class SchemaSecretRequirementWire(TypedDict):
    field: str
    candidates: list[str]


class PluginSchemaWire(TypedDict):
    name: str
    plugin_type: PluginKind
    description: str
    json_schema: JsonSchemaNode
    knob_schema: Mapping[str, JsonValue]
    usage_when_not_to_use: str | None
    composer_hints: list[ComposerHintWire]
    secret_requirements: list[SchemaSecretRequirementWire]
    web_config_authority: str
    policy_capabilities: list[PolicyCapabilityWire]
    aggregation_output_modes: list[AggregationOutputMode]


@dataclass(frozen=True, slots=True)
class PluginSchemaSnapshot:
    name: str
    plugin_type: PluginKind
    description: str
    json_schema: JSONSchemaSnapshot
    knob_schema: KnobSchemaSnapshot
    usage_when_not_to_use: str | None
    composer_hints: tuple[ComposerHint, ...]
    secret_requirements: tuple[SchemaSecretRequirement, ...]
    web_config_authority: WebConfigAuthority
    policy_capabilities: tuple[CapabilityDeclaration, ...]
    aggregation_output_modes: tuple[AggregationOutputMode, ...] = ()


def _bad() -> FrameworkBugError:
    return FrameworkBugError("get_plugin_schema producer returned malformed data")


def _text(value: object) -> str:
    if type(value) is not str:
        raise _bad()
    return value


def _tuple(value: object) -> tuple[object, ...]:
    if type(value) is not tuple:
        raise _bad()
    return value


def _texts(value: object) -> tuple[str, ...]:
    return tuple(_text(item) for item in _tuple(value))


def _hints(value: object) -> tuple[ComposerHint, ...]:
    try:
        return tuple(admit_composer_hint(item) for item in _tuple(value))
    except (TypeError, ValueError):
        raise _bad() from None


def _secret(value: object, *, owned: bool) -> SchemaSecretRequirement:
    if owned:
        if type(value) is not SchemaSecretRequirement:
            raise _bad()
    elif type(value) is PluginSecretRequirement:
        if set(dict(value)) != {"field", "candidates"}:
            raise _bad()
    else:
        raise _bad()
    return SchemaSecretRequirement(_text(value.field), _texts(value.candidates))


def _capability(value: object) -> CapabilityDeclaration:
    if type(value) is not CapabilityDeclaration:
        raise _bad()
    if (
        type(value.capability) is not PluginCapability
        or (value.control_role is not None and type(value.control_role) is not ControlRole)
        or type(value.blocks_positive_detection) is not bool
    ):
        raise _bad()
    try:
        return CapabilityDeclaration(value.capability, value.control_role, value.blocks_positive_detection)
    except ValueError:
        raise _bad() from None


def valid_aggregation_output_modes(plugin_kind: str, modes: tuple[str, ...]) -> bool:
    return modes in ((), ("transform",), ("transform", "passthrough")) and (plugin_kind == "transform" or not modes)


def _snapshot(value: object) -> PluginSchemaSnapshot:
    if type(value) is PluginSchemaInfo:
        if set(dict(value)) != {field.name for field in fields(PluginSchemaSnapshot)}:
            raise _bad()
        json_schema = parse_json_schema(value.json_schema)
        knob_schema = parse_knob_schema(value.knob_schema)
    elif type(value) is PluginSchemaSnapshot:
        if type(value.json_schema) is not JSONSchemaSnapshot or type(value.knob_schema) is not KnobSchemaSnapshot:
            raise _bad()
        json_schema = readmit_json_schema(value.json_schema)
        knob_schema = readmit_knob_schema(value.knob_schema)
    else:
        raise _bad()
    plugin_type = _text(value.plugin_type)
    if plugin_type not in ("source", "transform", "sink") or type(value.web_config_authority) is not WebConfigAuthority:
        raise _bad()
    modes = _texts(value.aggregation_output_modes)
    if not valid_aggregation_output_modes(plugin_type, modes):
        raise _bad()
    return PluginSchemaSnapshot(
        _text(value.name),
        cast(PluginKind, plugin_type),
        _text(value.description),
        json_schema,
        knob_schema,
        None if value.usage_when_not_to_use is None else _text(value.usage_when_not_to_use),
        _hints(value.composer_hints),
        tuple(_secret(item, owned=type(value) is PluginSchemaSnapshot) for item in _tuple(value.secret_requirements)),
        value.web_config_authority,
        tuple(_capability(item) for item in _tuple(value.policy_capabilities)),
        cast(tuple[AggregationOutputMode, ...], modes),
    )


class MalformedSchemaSecretRequirementsError(ValueError):
    """The secret requirements do not match their wire shape."""


def read_schema_secret_requirements_wire(value: JsonValue) -> tuple[SchemaSecretRequirement, ...]:
    if type(value) is not list:
        raise MalformedSchemaSecretRequirementsError("secret requirements must be a list")
    secrets: list[SchemaSecretRequirement] = []
    for item in value:
        if type(item) is not dict or set(item) != {"field", "candidates"}:
            raise MalformedSchemaSecretRequirementsError("secret requirement has an invalid wire shape")
        field, candidates = item["field"], item["candidates"]
        if type(field) is not str or type(candidates) is not list:
            raise MalformedSchemaSecretRequirementsError("secret requirement has invalid fields")
        names: list[str] = []
        for candidate in candidates:
            if type(candidate) is not str:
                raise MalformedSchemaSecretRequirementsError("secret requirement candidate must be a string")
            names.append(candidate)
        secrets.append(SchemaSecretRequirement(field, tuple(names)))
    return tuple(secrets)


def read_plugin_schema_wire(value: JsonValue) -> PluginSchemaSnapshot:
    """Read the canonical JSON form emitted by this response contract."""
    if type(value) is not dict or set(value) != {field.name for field in fields(PluginSchemaSnapshot)}:
        raise _bad()
    name = _text(value["name"])
    kind = _text(value["plugin_type"])
    if kind not in ("source", "transform", "sink"):
        raise _bad()
    hints_raw = value["composer_hints"]
    secrets_raw = value["secret_requirements"]
    capabilities_raw = value["policy_capabilities"]
    modes_raw = value["aggregation_output_modes"]
    if type(hints_raw) is not list or type(capabilities_raw) is not list or type(modes_raw) is not list:
        raise _bad()
    try:
        hints = tuple(admit_composer_hint(item) for item in hints_raw)
    except (TypeError, ValueError):
        raise _bad() from None
    try:
        secrets = read_schema_secret_requirements_wire(secrets_raw)
    except MalformedSchemaSecretRequirementsError as exc:
        raise _bad() from exc
    capabilities: list[CapabilityDeclaration] = []
    for item in capabilities_raw:
        if type(item) is not dict or set(item) != {"capability", "control_role", "blocks_positive_detection"}:
            raise _bad()
        capability = _text(item["capability"])
        role = item["control_role"]
        blocked = item["blocks_positive_detection"]
        if (role is not None and type(role) is not str) or type(blocked) is not bool:
            raise _bad()
        try:
            capabilities.append(
                CapabilityDeclaration(
                    PluginCapability(capability),
                    ControlRole(role) if role is not None else None,
                    blocked,
                )
            )
        except ValueError:
            raise _bad() from None
    modes = tuple(_text(item) for item in modes_raw)
    if not valid_aggregation_output_modes(kind, modes):
        raise _bad()
    authority = _text(value["web_config_authority"])
    try:
        owned_authority = WebConfigAuthority(authority)
    except ValueError:
        raise _bad() from None
    usage = value["usage_when_not_to_use"]
    return PluginSchemaSnapshot(
        name=name,
        plugin_type=cast(PluginKind, kind),
        description=_text(value["description"]),
        json_schema=parse_json_schema(value["json_schema"]),
        knob_schema=parse_knob_schema(value["knob_schema"]),
        usage_when_not_to_use=None if usage is None else _text(usage),
        composer_hints=hints,
        secret_requirements=secrets,
        web_config_authority=owned_authority,
        policy_capabilities=tuple(capabilities),
        aggregation_output_modes=cast(tuple[AggregationOutputMode, ...], modes),
    )


def _encode(value: PluginSchemaSnapshot) -> PluginSchemaWire:
    return {
        "name": value.name,
        "plugin_type": value.plugin_type,
        "description": value.description,
        "json_schema": value.json_schema.to_wire(),
        "knob_schema": value.knob_schema.to_wire(),
        "usage_when_not_to_use": value.usage_when_not_to_use,
        "composer_hints": [hint.to_wire() for hint in value.composer_hints],
        "secret_requirements": [item.to_wire() for item in value.secret_requirements],
        "web_config_authority": value.web_config_authority.value,
        "policy_capabilities": [
            {
                "capability": item.capability.value,
                "control_role": item.control_role.value if item.control_role is not None else None,
                "blocks_positive_detection": item.blocks_positive_detection,
            }
            for item in value.policy_capabilities
        ],
        "aggregation_output_modes": list(value.aggregation_output_modes),
    }


@dataclass(frozen=True, slots=True)
class AdmittedPluginSchemaResponse(AdmittedResponse):
    snapshot: PluginSchemaSnapshot
    contract: PluginSchemaResponseContract

    def to_wire(self) -> PluginSchemaWire:
        """Encode the admitted value; cache retrieval must call readmit first."""
        return _encode(self.snapshot)

    def readmit(self, contract: ResponseContract) -> AdmittedPluginSchemaResponse:
        if contract is not self.contract:
            raise FrameworkBugError("Cached plugin schema response contract changed")
        if type(self.snapshot) is not PluginSchemaSnapshot:
            raise FrameworkBugError("Cached plugin schema response has the wrong owned snapshot type")
        return self.contract.admit(self.snapshot)


class PluginSchemaResponseContract(ResponseContract):
    def admit(self, value: object) -> AdmittedPluginSchemaResponse:
        return AdmittedPluginSchemaResponse(_snapshot(value), self)


PLUGIN_SCHEMA_RESPONSE_CONTRACT = PluginSchemaResponseContract()
