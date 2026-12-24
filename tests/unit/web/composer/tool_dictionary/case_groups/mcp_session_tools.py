"""The MCP server's own session tools."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "new_session",
        "save_session",
        "load_session",
        "list_sessions",
        "delete_session",
        "generate_yaml",
    ),
)
