"""Composer hint validation available to catalog clients in a base install."""

from typing import Final

from elspeth.composer_mcp.session_tools import SESSION_TOOL_NAMES
from elspeth.contracts.plugin_assistance import ComposerHint, normalize_composer_hints
from elspeth.web.composer.capability_skill import (
    PLANNER_DISCOVERY_TOOL_NAMES,
    PLANNER_RECOVERY_TOOL_NAMES,
    PLANNER_TERMINAL_TOOL_NAME,
)

# The planner declares its catalogue separately from dispatch handlers.
# Keep only the remaining web names here so catalogue startup can validate
# requirements without loading the handler registry.
COMPOSER_TOOL_NAMES: Final = frozenset(
    {
        "change_substring",
        "clear_source",
        "create_blob",
        "delete_blob",
        "inspect_prompt_targets",
        "patch_node_options",
        "patch_output_options",
        "patch_source_options",
        "remove_edge",
        "remove_node",
        "remove_output",
        "report_composer_bug",
        "request_advisor_hint",
        "request_interpretation_review",
        "set_metadata",
        "set_output",
        "set_pipeline",
        "set_source",
        "set_source_from_blob",
        "set_source_from_blobs",
        "splice_transform",
        "update_blob",
        "upsert_edge",
        "upsert_node",
        "wire_blob_inline_ref",
        "wire_secret_ref",
        *SESSION_TOOL_NAMES,
        *PLANNER_DISCOVERY_TOOL_NAMES,
        *PLANNER_RECOVERY_TOOL_NAMES,
        PLANNER_TERMINAL_TOOL_NAME,
    }
)


def validate_hint_requirements(hints: tuple[ComposerHint, ...] | list[ComposerHint]) -> tuple[ComposerHint, ...]:
    """Freeze plugin guidance and reject requirements outside the Composer tool registry."""
    normalized = normalize_composer_hints(hints)
    for hint in normalized:
        unknown = hint.requires_tools - COMPOSER_TOOL_NAMES
        if unknown:
            raise ValueError(f"unknown composer tool in hint requirements: {sorted(unknown)}")
    return normalized
