"""Reads of session files and attachments."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "list_blobs",
        "list_composer_blobs",
        "get_blob_metadata",
        "get_blob_content",
        "read_attachment",
        "inspect_source",
    ),
)
