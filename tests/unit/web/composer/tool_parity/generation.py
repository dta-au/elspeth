"""Argument path specimens for the generation tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "get_plugin_schema",
        "get_expression_grammar",
        "explain_validation_error",
        "get_plugin_assistance",
        "get_audit_info",
        "list_models",
        "preview_pipeline",
        "diff_pipeline",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
