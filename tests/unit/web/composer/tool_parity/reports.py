"""Argument path specimens for the reports tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "report_composer_bug",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
