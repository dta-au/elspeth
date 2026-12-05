"""Argument path specimens for the sources tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "list_sources",
        "set_source",
        "patch_source_options",
        "clear_source",
        "set_source_from_blob",
        "set_source_from_blobs",
        "inspect_source",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
