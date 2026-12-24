"""Reads of the plugin catalogue and the fixed references."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import FULL, PLANNER, WEB, CaseGroup

GROUP = CaseGroup(
    tools=(
        "list_sources",
        "list_transforms",
        "list_sinks",
        "get_plugin_schema",
        "get_plugin_assistance",
        "get_expression_grammar",
        "explain_validation_error",
        "list_models",
        "get_audit_info",
    ),
    inputs={
        ("get_expression_grammar", "read"): "{}",
        ("get_expression_grammar", "extra"): '{"extra":true}',
    },
    variants={
        ("get_expression_grammar", "read"): FULL,
        ("get_expression_grammar", "extra"): FULL,
        ("get_expression_grammar", "root-repair"): (*WEB, *PLANNER),
        ("get_expression_grammar", "false-marker"): PLANNER,
        ("get_expression_grammar", "repeat"): PLANNER,
        ("get_expression_grammar", "omitted"): PLANNER,
    },
)
