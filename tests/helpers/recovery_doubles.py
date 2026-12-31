"""Doubles for the services that a recovery pass uses."""

from __future__ import annotations

from unittest.mock import Mock

from elspeth.web.execution.service import ExecutionServiceImpl


def execution_service_double() -> Mock:
    """An execution service without a run at work and without a run that its worker left open."""
    execution = Mock(spec=ExecutionServiceImpl)
    execution.get_live_run_ids.return_value = frozenset()
    execution.get_left_open_runs.return_value = frozenset()
    # Audit-only runs have no payload root. Managed cases supply the verified binding.
    execution.recovery_payload_binding.return_value = None
    return execution
