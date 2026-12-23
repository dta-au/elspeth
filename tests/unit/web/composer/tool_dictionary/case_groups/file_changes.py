"""Changes of session files, and draft edits that bind a file."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "create_blob",
        "update_blob",
        "delete_blob",
        "report_composer_bug",
        "wire_blob_inline_ref",
        "set_source_from_blob",
        "set_source_from_blobs",
    ),
)
