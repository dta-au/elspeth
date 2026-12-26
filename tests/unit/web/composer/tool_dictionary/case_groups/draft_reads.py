"""Reads of the current draft."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import COMMON, PLANNER, SENIOR, WEB, CaseGroup

GROUP = CaseGroup(
    tools=(
        "get_pipeline_state",
        "preview_pipeline",
        "diff_pipeline",
        "inspect_prompt_targets",
    ),
    inputs={
        ("inspect_prompt_targets", "multipart"): '{"node_id":"code_themes"}',
        ("inspect_prompt_targets", "missing"): '{"node_id":"missing"}',
        ("inspect_prompt_targets", "extra"): '{"node_id":"code_themes","extra":true}',
    },
    variants={
        ("inspect_prompt_targets", "multipart"): COMMON,
        ("inspect_prompt_targets", "missing"): COMMON,
        ("inspect_prompt_targets", "excluded"): (*PLANNER, *SENIOR),
        ("inspect_prompt_targets", "extra"): COMMON,
        ("inspect_prompt_targets", "root-repair"): WEB,
        ("inspect_prompt_targets", "empty"): ("discovery",),
        ("inspect_prompt_targets", "malformed"): ("discovery",),
    },
)
