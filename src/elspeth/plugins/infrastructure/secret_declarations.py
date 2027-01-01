"""Shared trusted declarations for secret-bearing plugin option paths."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from elspeth.contracts import SinkProtocol, SourceProtocol, TransformProtocol

PluginClass = type[SourceProtocol] | type[TransformProtocol] | type[SinkProtocol]
SECRET_CONFIG_FIELD_MARKER = "elspeth_secret_config"


class SecretDeclarationSchemaNode(BaseModel):
    """Owned recursive view of the JSON-Schema fields used by this walk."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    reference: str | None = Field(default=None, alias="$ref")
    definitions: dict[str, SecretDeclarationSchemaNode] = Field(default_factory=dict, alias="$defs")
    properties: dict[str, SecretDeclarationSchemaNode] = Field(default_factory=dict)
    marker: bool | tuple[str, ...] | None = Field(default=None, alias=SECRET_CONFIG_FIELD_MARKER)
    any_of: tuple[SecretDeclarationSchemaNode, ...] = Field(default=(), alias="anyOf")
    one_of: tuple[SecretDeclarationSchemaNode, ...] = Field(default=(), alias="oneOf")
    all_of: tuple[SecretDeclarationSchemaNode, ...] = Field(default=(), alias="allOf")


def _schema_secret_paths(
    node: SecretDeclarationSchemaNode,
    *,
    root: SecretDeclarationSchemaNode,
    prefix: tuple[str, ...] = (),
    active_refs: frozenset[str] = frozenset(),
) -> frozenset[tuple[str, ...]]:
    reference = node.reference
    if reference is not None and reference.startswith("#/$defs/"):
        if reference in active_refs:
            return frozenset()
        definition_name = reference.removeprefix("#/$defs/")
        if definition_name not in root.definitions:
            raise ValueError(f"Secret declaration schema has an unresolved reference: {reference}")
        return _schema_secret_paths(
            root.definitions[definition_name],
            root=root,
            prefix=prefix,
            active_refs=active_refs | {reference},
        )
    paths: set[tuple[str, ...]] = set()
    for field_name, field_schema in node.properties.items():
        path = (*prefix, field_name)
        marker = field_schema.marker
        if marker is True:
            paths.add(path)
        elif type(marker) is tuple:
            for child in marker:
                if not child:
                    raise TypeError("Secret config child marks must be non-empty strings")
                paths.add((*path, child))
        paths.update(_schema_secret_paths(field_schema, root=root, prefix=path, active_refs=active_refs))
    for branch in (*node.any_of, *node.one_of, *node.all_of):
        paths.update(_schema_secret_paths(branch, root=root, prefix=prefix, active_refs=active_refs))
    return frozenset(paths)


def declared_secret_config_paths(schema: SecretDeclarationSchemaNode) -> frozenset[tuple[str, ...]]:
    """Return exact secret paths from a parsed, owned schema view."""
    return _schema_secret_paths(schema, root=schema)


def declared_plugin_secret_config_paths(plugin_class: PluginClass) -> frozenset[tuple[str, ...]]:
    """Return exact secret paths without inferring from names, wording or values."""
    schema = SecretDeclarationSchemaNode.model_validate(plugin_class.get_config_schema())
    return declared_secret_config_paths(schema)
