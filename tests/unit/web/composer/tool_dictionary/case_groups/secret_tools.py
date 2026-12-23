"""Tools that name secret references. No case may hold a secret value."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "list_secret_refs",
        "validate_secret_ref",
        "wire_secret_ref",
    ),
)
