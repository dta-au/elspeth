"""Shared trusted declarations for secret-bearing plugin option paths."""

from __future__ import annotations

from elspeth.contracts import SinkProtocol, SourceProtocol, TransformProtocol

PluginClass = type[SourceProtocol] | type[TransformProtocol] | type[SinkProtocol]


def declared_plugin_secret_config_paths(plugin_class: PluginClass) -> frozenset[tuple[str, ...]]:
    """Return exact secret paths without inferring from names, wording or values."""
    discovery_paths = frozenset((field_name,) for field_name in plugin_class.discovery_secret_requirements)
    return plugin_class.secret_config_paths | discovery_paths
