"""Secret-ref field placement policy for web-authored pipelines."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from pydantic import BaseModel

from elspeth.contracts.emitted_option import EmittedOptionValue, emitted_option_entries, emitted_option_fields
from elspeth.plugins.infrastructure.secret_declarations import PluginClass, declared_plugin_secret_config_paths

if TYPE_CHECKING:
    from elspeth.plugins.infrastructure.base import BaseTransform


def plugin_secret_config_paths(component_type: str, plugin_name: str) -> frozenset[tuple[str, ...]]:
    plugin = next((item for item in _registered_plugins(component_type) if item.name == plugin_name), None)
    return frozenset({()}) if plugin is None else declared_plugin_secret_config_paths(plugin)


def allowed_secret_ref_fields_text(
    component_type: str,
    plugin_name: str,
    *,
    extra_paths: Collection[tuple[str, ...]] = frozenset(),
) -> str:
    """Human-readable credential field policy for validation errors."""
    paths = sorted(plugin_secret_config_paths(component_type, plugin_name) | frozenset(extra_paths))
    return ", ".join(".".join(path) for path in paths) or "none declared"


def emitted_option_values_for_secret_placement(
    component_type: str,
    plugin_name: str,
    options: object,
) -> tuple[EmittedOptionValue, ...]:
    """Return the emitted option values in ``options`` that may not hold a secret reference.

    The values come from the plugin config model's ``EmittedToOutput``
    declarations through :func:`emitted_option_entries`, the same authority the
    settings loader's pre-expansion guard uses, and, for a transform, from its
    ``output_naming_config_keys``. Declarations that guard only against
    environment expansion are included, because resolving a secret reference
    writes its value in the same way expansion does.

    An unregistered plugin name yields nothing here; naming a plugin that does
    not exist is reported by plugin validation.
    """
    return tuple(
        emitted_option_entries(
            _registered_config_model(component_type, plugin_name),
            options,
            for_env_expansion=True,
            top_level_declarations=_output_naming_declarations(component_type, plugin_name),
        )
    )


def emitted_option_names_for_secret_placement(component_type: str, plugin_name: str) -> dict[str, str]:
    """Return ``{option_name: reason}`` for the plugin's top-level emitted options.

    The declaration-only form of
    :func:`emitted_option_values_for_secret_placement`, for callers that have an
    option path but no option values, such as secret wiring rules in settings.
    """
    declared = emitted_option_fields(_registered_config_model(component_type, plugin_name), for_env_expansion=True)
    # An option declared both ways keeps its EmittedToOutput reason.
    return {**_output_naming_declarations(component_type, plugin_name), **declared}


def _output_naming_declarations(component_type: str, plugin_name: str) -> dict[str, str]:
    """Return ``{option_name: reason}`` for a registered transform's output-naming options."""
    if component_type != "transform":
        return {}
    plugin_class = _registered_transform_class(plugin_name)
    if plugin_class is None:
        return {}
    from elspeth.plugins.infrastructure.output_naming import output_naming_option_fields

    return output_naming_option_fields(plugin_class)


def _registered_transform_class(plugin_name: str) -> type[BaseTransform] | None:
    """Return a transform class by name from the live registry, if registered."""
    from elspeth.plugins.infrastructure.manager import registered_transform_classes

    for plugin_class in registered_transform_classes():
        if plugin_class.name == plugin_name:
            return plugin_class
    return None


def _registered_config_model(component_type: str, plugin_name: str) -> type[BaseModel] | None:
    """Return the registered plugin's bare config model, or ``None``.

    The lookup compares names, as the settings loader's guard does, rather than
    hashing an unvalidated authored value. The bare model is used, as there:
    an authored ``provider`` does not choose which declarations apply.
    """
    plugin = next((item for item in _registered_plugins(component_type) if item.name == plugin_name), None)
    model = None if plugin is None else plugin.get_config_model()
    if model is None:
        return model
    if not issubclass(model, BaseModel):
        raise TypeError(f"{plugin_name} configuration model must inherit BaseModel")
    return model


def _registered_plugins(component_type: str) -> Collection[PluginClass]:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    manager = get_shared_plugin_manager()
    if component_type == "source":
        return manager.get_sources()
    if component_type == "transform":
        return manager.get_transforms()
    if component_type == "sink":
        return manager.get_sinks()
    raise ValueError(f"secret placement: unknown component type {component_type!r}")
