# tests/unit/mcp/test_contract_tools.py
"""Tests for MCP server contract analysis type contracts.

Migrated from tests/mcp/test_contract_tools.py.
Tests that require LandscapeDB (actual contract queries, SQL blocklist tests)
are deferred to integration tier.
"""


class TestContractFieldTypedDictIncludesNullable:
    """Bug fix for elspeth-7fec8cecec: ContractField and FieldExplanation must include nullable."""

    def test_contract_field_has_nullable_key(self) -> None:
        """ContractField TypedDict must include 'nullable' key."""
        from elspeth.mcp.types import ContractField

        assert "nullable" in ContractField.__annotations__
        assert ContractField.__annotations__["nullable"] is bool

    def test_field_explanation_has_nullable_key(self) -> None:
        """FieldExplanation TypedDict must include 'nullable' key."""
        from elspeth.mcp.types import FieldExplanation

        assert "nullable" in FieldExplanation.__annotations__
        assert FieldExplanation.__annotations__["nullable"] is bool


class TestFailureValidationErrorNamesItsSource:
    """A rejected source row always has its source node, so its plugin is never empty."""

    def test_plugin_and_node_are_always_present(self) -> None:
        from elspeth.core.landscape.schema import validation_errors_table
        from elspeth.mcp.types import FailureValidationError

        assert FailureValidationError.__annotations__["plugin"] is str
        assert FailureValidationError.__annotations__["node_id"] is str
        assert validation_errors_table.c.node_id.nullable is False
