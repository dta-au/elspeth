"""Output-field naming declarations shared by plugin admission callers."""

from __future__ import annotations

from elspeth.contracts.emitted_option import emitted_option_fields
from elspeth.plugins.infrastructure.base import BaseTransform


def output_naming_option_fields(plugin_class: type[BaseTransform]) -> dict[str, str]:
    """Return output-field naming options not already marked as emitted values."""
    explicitly_emitted = emitted_option_fields(plugin_class.get_config_model())
    return {
        option_name: "this option names a field the transform writes, so its value becomes "
        "a key in row data and a column in downstream artifacts"
        for option_name in plugin_class.output_naming_config_keys
        if option_name not in explicitly_emitted
    }
