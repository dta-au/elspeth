"""Argument path specimens for the secrets tool plane."""

from tests.unit.web.composer.tool_parity import ToolParityFixture

PENDING: frozenset[str] = frozenset(
    {
        "list_secret_refs",
        "validate_secret_ref",
        "wire_secret_ref",
    }
)
FIXTURES: tuple[ToolParityFixture, ...] = ()
