"""Secret-ref field placement policy for web-authored pipelines."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, cast

from pydantic import BaseModel

from elspeth.contracts.emitted_option import emitted_option_fields, emitted_option_values
from elspeth.core.secrets import SECRET_FIELD_NAMES, SECRET_FIELD_SUFFIXES, STRUCTURAL_FIELD_EXEMPTIONS

if TYPE_CHECKING:
    from elspeth.plugins.infrastructure.base import BaseTransform

_PLUGIN_SPECIFIC_SECRET_REF_FIELDS: dict[tuple[str, str], frozenset[str]] = {
    ("sink", "database"): frozenset({"url"}),
}


def allowed_secret_ref_fields(component_type: str, plugin_name: str) -> frozenset[str]:
    """Return plugin-specific non-heuristic fields that may carry secret refs."""
    # This policy projection runs before plugin-identity admission, so compare
    # against known names without hashing an unvalidated authored value.
    for (allowed_type, allowed_name), fields in _PLUGIN_SPECIFIC_SECRET_REF_FIELDS.items():
        if component_type == allowed_type and plugin_name == allowed_name:
            return fields
    return frozenset()


def allowed_secret_ref_fields_text(
    component_type: str,
    plugin_name: str,
    *,
    extra_fields: Collection[str] = frozenset(),
) -> str:
    """Human-readable credential field policy for validation errors."""
    exact_names = sorted(SECRET_FIELD_NAMES | allowed_secret_ref_fields(component_type, plugin_name) | frozenset(extra_fields))
    suffixes = ", ".join(SECRET_FIELD_SUFFIXES)
    exemptions = ", ".join(sorted(STRUCTURAL_FIELD_EXEMPTIONS))
    return f"{', '.join(exact_names)} or fields ending in {suffixes} (structural fields {exemptions} excepted)"


def emitted_option_values_for_secret_placement(
    component_type: str,
    plugin_name: str,
    options: object,
) -> tuple[tuple[str, object, str], ...]:
    """Return the emitted option values in ``options`` that may not hold a secret reference.

    The values come from the plugin config model's ``EmittedToOutput``
    declarations through :func:`emitted_option_values`, the same authority the
    settings loader's pre-expansion guard uses. Declarations that guard only
    against environment expansion are included, because resolving a secret
    reference writes its value in the same way expansion does.

    An unregistered plugin name yields nothing here; naming a plugin that does
    not exist is reported by plugin validation.
    """
    from elspeth.plugins.infrastructure.output_naming import output_naming_option_fields

    values = tuple(emitted_option_values(_registered_config_model(component_type, plugin_name), options, for_env_expansion=True))
    if component_type != "transform" or not isinstance(options, Mapping):
        return values
    plugin_class = _registered_transform_class(plugin_name)
    if plugin_class is None:
        return values
    return values + tuple(
        (option_name, options[option_name], reason)
        for option_name, reason in output_naming_option_fields(plugin_class).items()
        if option_name in options
    )


def emitted_option_names_for_secret_placement(component_type: str, plugin_name: str) -> dict[str, str]:
    """Return ``{option_name: reason}`` for the plugin's top-level emitted options.

    The declaration-only form of
    :func:`emitted_option_values_for_secret_placement`, for callers that have an
    option path but no option values, such as secret wiring rules in settings.
    """
    from elspeth.plugins.infrastructure.output_naming import output_naming_option_fields

    declared = emitted_option_fields(_registered_config_model(component_type, plugin_name), for_env_expansion=True)
    if component_type == "transform":
        plugin_class = _registered_transform_class(plugin_name)
        if plugin_class is not None:
            for option_name, reason in output_naming_option_fields(plugin_class).items():
                declared.setdefault(option_name, reason)
    return declared


def _registered_transform_class(plugin_name: str) -> type[BaseTransform] | None:
    """Return a transform class by name from the live registry, if registered."""
    from elspeth.plugins.infrastructure.base import BaseTransform
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    for plugin_class in cast("list[type[object]]", get_shared_plugin_manager().get_transforms()):
        if not issubclass(plugin_class, BaseTransform):
            raise TypeError(f"registered transform class {plugin_class.__name__} must inherit BaseTransform")
        if plugin_class.name == plugin_name:
            return plugin_class
    return None


def _registered_config_model(component_type: str, plugin_name: str) -> type[BaseModel] | None:
    """Return the registered plugin's bare config model, or ``None``.

    The lookup compares names, as the settings loader's guard does, rather than
    hashing an unvalidated authored value. The bare model is used, as there:
    an authored ``provider`` does not choose which declarations apply.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    manager = get_shared_plugin_manager()
    if component_type == "source":
        models = [plugin.get_config_model() for plugin in manager.get_sources() if plugin.name == plugin_name]
    elif component_type == "transform":
        models = [plugin.get_config_model() for plugin in manager.get_transforms() if plugin.name == plugin_name]
    elif component_type == "sink":
        models = [plugin.get_config_model() for plugin in manager.get_sinks() if plugin.name == plugin_name]
    else:
        raise ValueError(f"secret placement: unknown component type {component_type!r}")
    if not models or models[0] is None:
        return None
    model = models[0]
    if not issubclass(model, BaseModel):
        raise TypeError(f"{plugin_name} configuration model must inherit BaseModel")
    return model
