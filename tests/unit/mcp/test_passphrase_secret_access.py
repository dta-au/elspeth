"""MCP passphrase access has one value-free structured outcome record."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from elspeth.mcp.server import _resolve_passphrase_from_environment


def test_mcp_passphrase_access_logs_success_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_PASSPHRASE", "held-value")
    with capture_logs() as success_logs:
        assert _resolve_passphrase_from_environment("MCP_PASSPHRASE") == "held-value"
    assert success_logs == [
        {
            "event": "secret_access",
            "log_level": "info",
            "occurrence_kind": "mcp",
            "outcome": "success",
            "principal_id": None,
            "secret_name": "MCP_PASSPHRASE",
        }
    ]

    monkeypatch.delenv("MCP_PASSPHRASE")
    with capture_logs() as failure_logs:
        assert _resolve_passphrase_from_environment("MCP_PASSPHRASE") is None
    assert failure_logs == [
        {
            "event": "secret_access",
            "log_level": "info",
            "occurrence_kind": "mcp",
            "outcome": "failure",
            "principal_id": None,
            "secret_name": "MCP_PASSPHRASE",
        }
    ]
