"""Argument path specimens for the sessions tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "get_pipeline_state",
        "set_pipeline",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
