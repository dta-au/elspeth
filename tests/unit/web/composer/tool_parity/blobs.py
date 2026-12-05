"""Argument path specimens for the blobs tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "list_blobs",
        "list_composer_blobs",
        "get_blob_metadata",
        "get_blob_content",
        "read_attachment",
        "create_blob",
        "update_blob",
        "delete_blob",
        "wire_blob_inline_ref",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
