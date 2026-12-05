"""Argument path specimens for the transforms tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "list_transforms",
        "list_sinks",
        "upsert_node",
        "splice_transform",
        "upsert_edge",
        "remove_node",
        "remove_edge",
        "set_metadata",
        "patch_node_options",
        "inspect_prompt_targets",
        "change_substring",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
