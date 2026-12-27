"""Reads of the plugin catalogue and the fixed references."""

from tests.unit.web.composer.tool_dictionary.case_groups.base import FULL, PLANNER, SENIOR, STAGED, STRICT, WEB, CaseGroup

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
        ("get_expression_grammar", "array"): "[]",
        ("get_expression_grammar", "text-arguments"): '"{}"',
        ("get_expression_grammar", "number-arguments"): "7",
        ("get_expression_grammar", "repeat"): "{}",
        ("get_expression_grammar", "explicit"): "{}",
    },
    variants={
        ("get_expression_grammar", "read"): FULL,
        ("get_expression_grammar", "extra"): FULL,
        ("get_expression_grammar", "root-repair"): (*WEB, *PLANNER, *SENIOR, "mcp"),
        ("get_expression_grammar", "false-marker"): (*WEB, *PLANNER, *SENIOR),
        ("get_expression_grammar", "true-marker"): ("web.none", "planner.none", "senior.none"),
        ("get_expression_grammar", "repeat"): FULL,
        ("get_expression_grammar", "array"): FULL,
        ("get_expression_grammar", "unmarked"): STRICT,
        ("get_expression_grammar", "text-marker"): STRICT,
        ("get_expression_grammar", "marked-extra"): STRICT,
        ("get_expression_grammar", "omitted"): (*PLANNER, *SENIOR),
        ("get_expression_grammar", "explicit"): STAGED,
        ("get_expression_grammar", "null-arguments"): ("mcp",),
        ("get_expression_grammar", "left-out"): ("mcp",),
        # Only an MCP client can send these on a line of their own. Everywhere else they are refused like an array.
        ("get_expression_grammar", "text-arguments"): ("mcp",),
        ("get_expression_grammar", "number-arguments"): ("mcp",),
    },
)
