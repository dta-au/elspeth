"""Tools that wait for an advisor or a user review."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "request_advisor_hint",
        "request_interpretation_review",
    ),
)
