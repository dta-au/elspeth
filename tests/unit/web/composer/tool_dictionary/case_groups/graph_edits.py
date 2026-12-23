"""Edits of single parts of the draft."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import COMMON, WEB, CaseGroup

GROUP = CaseGroup(
    tools=(
        "set_metadata",
        "set_source",
        "patch_source_options",
        "clear_source",
        "upsert_node",
        "upsert_edge",
        "remove_node",
        "remove_edge",
        "patch_node_options",
        "change_substring",
        "splice_transform",
        "set_output",
        "remove_output",
        "patch_output_options",
    ),
    inputs={
        ("set_metadata", "rename"): '{"patch":{"name":"Dispatch"}}',
        ("set_metadata", "extra"): '{"patch":{"name":"Dispatch"},"extra":true}',
    },
    variants={
        ("set_metadata", "rename"): COMMON,
        ("set_metadata", "extra"): COMMON,
        ("set_metadata", "root-repair"): WEB,
        ("set_metadata", "approval-accept"): WEB,
        ("set_metadata", "approval-reject"): WEB,
        ("set_metadata", "approval-stale"): WEB,
        ("set_metadata", "approval-equal"): WEB,
    },
)
