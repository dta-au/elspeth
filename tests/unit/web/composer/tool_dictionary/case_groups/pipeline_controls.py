"""The whole-pipeline edit and the planner's closing calls."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup

GROUP = CaseGroup(
    tools=(
        "set_pipeline",
        "emit_pipeline_proposal",
        "handoff_to_user",
        "restore_parked_graph",
    ),
)
