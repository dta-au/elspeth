"""Owned catalog models and their shared response fields.

All schemas in this module are Tier 1 responses describing system-owned
plugin metadata.  They inherit from ``_StrictResponse`` so that any
backend emission of a wrong type (or an extra field a frontend feature
flag would later quietly read) crashes at construction time instead of
reaching the UI.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, JsonValue, PlainSerializer

from elspeth.contracts.enums import DerivedAuditCharacteristics
from elspeth.contracts.plugin_assistance import ComposerHint, ComposerHintWire, admit_composer_hint
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, ControlMode, PluginCapability, WebConfigAuthority

PluginKind = Literal["source", "transform", "sink"]
AggregationOutputMode = Literal["transform", "passthrough"]


def catalog_hint_texts(hints: tuple[ComposerHint, ...]) -> list[str]:
    """Project every catalog hint to text in author order for public browsing."""
    return [hint.text for hint in hints]


def _admit_catalog_hints(value: object) -> tuple[ComposerHint, ...]:
    if type(value) not in (tuple, list):
        raise ValueError("composer_hints must be a sequence of objects")
    try:
        return tuple(admit_composer_hint(hint) for hint in cast(Sequence[object], value))
    except TypeError as exc:
        raise ValueError("composer_hints must contain objects with text and requires_tools") from exc


def _serialize_catalog_hints(hints: tuple[ComposerHint, ...]) -> list[ComposerHintWire]:
    return [hint.to_wire() for hint in hints]


type _CatalogHints = Annotated[tuple[ComposerHint, ...], BeforeValidator(_admit_catalog_hints), PlainSerializer(_serialize_catalog_hints)]


class _StrictResponse(BaseModel):
    """Tier 1 base for catalog responses — no coercion, no extras."""

    model_config = ConfigDict(strict=True, extra="forbid")


class ConfigFieldSummary(_StrictResponse):
    """Summary of a single field in a plugin's config model."""

    name: str
    type: str
    required: bool
    description: str | None = None
    default: Any | None = None


class PluginSecretRequirement(_StrictResponse):
    """Secret inventory requirement for composer plugin discovery.

    ``candidates`` names browser-safe secret refs, never secret values. Empty
    means the plugin requires the field to be wired to some available secret,
    but does not declare a canonical inventory name.
    """

    field: str
    candidates: tuple[str, ...] = ()


class _PluginSummaryFields[HintsT](_StrictResponse):
    """Lightweight plugin info for catalog browsing.

    Reference-content fields let the catalog drawer render persona-facing
    guidance instead of a bare name and description. They remain optional
    on the wire for third-party and legacy compatibility. Repository tests
    require every registered built-in to provide complete reference content;
    external entries may still omit individual fields.

    `audit_characteristics` is the catalog service's *derived* set:
    declared characteristics from the plugin class composed with the
    characteristic inferred from `determinism`, then sorted into a
    deterministic tuple for stable wire-format ordering. Quarantine
    behaviour is author-declared (the `_on_validation_failure` signal
    is a per-instance attribute and cannot be inferred from the class
    object). See `CatalogServiceImpl._derive_audit_characteristics`.
    """

    name: str
    description: str
    plugin_type: PluginKind
    config_fields: list[ConfigFieldSummary]

    # Phase 7A reference-content fields
    usage_when_to_use: str | None = None
    usage_when_not_to_use: str | None = None
    example_use: str | None = None
    capability_tags: tuple[str, ...] = ()
    aggregation_output_modes: tuple[AggregationOutputMode, ...] = ()
    web_config_authority: WebConfigAuthority = WebConfigAuthority.USER_CONFIGURABLE
    policy_capabilities: tuple[CapabilityDeclaration, ...] = ()
    audit_characteristics: DerivedAuditCharacteristics = ()

    # JIT-hints Phase 1: discovery-time composer hints. Populated from
    # ``plugin_cls.get_agent_assistance(issue_code=None).composer_hints``
    # when the plugin overrides the hook; ``()`` otherwise. Advisory
    # coaching only — not contract, not audit-hashed.
    composer_hints: HintsT

    # Secret availability gate for composer discovery. The composer filters
    # plugins with unsatisfied requirements before exposing them to the LLM.
    secret_requirements: tuple[PluginSecretRequirement, ...] = ()


class PluginSummaryUpdate(TypedDict):
    """The fields of a plugin summary that an operator profile replaces."""

    config_fields: list[ConfigFieldSummary]
    composer_hints: _CatalogHints
    secret_requirements: tuple[PluginSecretRequirement, ...]
    usage_when_not_to_use: str | None
    usage_when_to_use: NotRequired[str]
    example_use: NotRequired[str]


class PluginSummary(_PluginSummaryFields[_CatalogHints]):
    """Owned plugin summary with its discovery guidance."""

    composer_hints: _CatalogHints = ()


class _PluginSchemaFields[HintsT](_StrictResponse):
    """Full plugin schema detail for the composer.

    ``json_schema`` contains the raw output of ``ConfigModel.model_json_schema()``.
    It is ``{}`` (empty dict) when the plugin has no configuration model
    (e.g., the ``null`` source).
    """

    model_config = ConfigDict(allow_inf_nan=False)

    name: str
    plugin_type: PluginKind
    description: str
    json_schema: dict[str, Any]
    knob_schema: dict[str, JsonValue]
    """Lowered composer knob schema, computed once at catalog load."""
    # The plugin's own stated prohibition, the same text (and the same
    # operator-profile projection) as PluginSummary.usage_when_not_to_use.
    # Carried here because the list_transforms selection index does not carry
    # it: the discovery digest points an omitted transform prohibition here.
    usage_when_not_to_use: str | None = None

    # JIT-hints Phase 1: same semantics as PluginSummary.composer_hints.
    # Carried on the full-schema response so an LLM that asked for the
    # schema (e.g. to introspect config fields before set_source) sees
    # the same hints it would have seen from list_*. Avoids requiring
    # a follow-up get_plugin_assistance call to surface the hints.
    composer_hints: HintsT

    # Mirrors PluginSummary.secret_requirements on the full-schema surface so
    # get_plugin_schema and get_plugin_assistance can enforce the same gate.
    secret_requirements: tuple[PluginSecretRequirement, ...] = ()
    web_config_authority: WebConfigAuthority = WebConfigAuthority.USER_CONFIGURABLE
    policy_capabilities: tuple[CapabilityDeclaration, ...] = ()
    aggregation_output_modes: tuple[AggregationOutputMode, ...] = ()


class PluginSchemaInfo(_PluginSchemaFields[_CatalogHints]):
    """Owned plugin schema with its discovery guidance."""

    composer_hints: _CatalogHints = ()

    def named_knob_fields(self) -> Iterator[tuple[str, dict[str, JsonValue]]]:
        """Read the named fields common to catalog and policy-view knob schemas."""
        fields = self.knob_schema["fields"]
        if type(fields) is not list:
            raise TypeError("Catalog knob schema fields must be a list")
        for field in fields:
            if type(field) is not dict or type(name := field["name"]) is not str:
                raise TypeError("Catalog knob fields must be objects with string names")
            yield name, field


class PluginPolicyCapabilityGroup(_StrictResponse):
    capability: PluginCapability
    available_plugin_ids: tuple[str, ...]


class PluginPolicySelection(_StrictResponse):
    capability: PluginCapability
    plugin_id: str | None


class PluginPolicyControlMode(_StrictResponse):
    capability: PluginCapability
    mode: ControlMode


class PluginPolicyResponse(_StrictResponse):
    principal_scope: str
    snapshot_fingerprint: str
    policy_hash: str
    available_plugin_ids: tuple[str, ...]
    capability_groups: tuple[PluginPolicyCapabilityGroup, ...]
    selections: tuple[PluginPolicySelection, ...]
    control_modes: tuple[PluginPolicyControlMode, ...]
