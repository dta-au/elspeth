"""Argument path specimens for the outputs tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "set_output",
        "remove_output",
        "patch_output_options",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
