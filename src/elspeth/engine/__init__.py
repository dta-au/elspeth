"""SDA Engine: Orchestration with complete audit trails.

This module provides the execution engine for ELSPETH pipelines:
- Orchestrator: Full run lifecycle management
- PipelineConfig: Runtime pipeline wiring passed to the orchestrator
- RunResult: Terminal run status and accounting returned by the orchestrator

To run a complete YAML configuration from Python, the CLI bootstrap prepares
the plugins, graph, payload store and audit catalog for the orchestrator.

    from pathlib import Path

    from elspeth.cli import bootstrap_and_run

    result = bootstrap_and_run(Path("examples/threshold_gate/settings.yaml"))
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from elspeth.contracts.errors import MaxRetriesExceeded

if TYPE_CHECKING:
    from elspeth.engine.orchestrator import (
        AggregationFlushResult,
        ExecutionCounters,
        Orchestrator,
        PipelineConfig,
        RouteValidationError,
        RowPlugin,
        RunResult,
    )

_ORCHESTRATOR_EXPORTS = {
    "AggregationFlushResult",
    "ExecutionCounters",
    "Orchestrator",
    "PipelineConfig",
    "RouteValidationError",
    "RowPlugin",
    "RunResult",
}

__all__ = [
    "AggregationFlushResult",
    "ExecutionCounters",
    "MaxRetriesExceeded",
    "Orchestrator",
    "PipelineConfig",
    "RouteValidationError",
    "RowPlugin",
    "RunResult",
]


def __getattr__(name: str) -> Any:
    if name in _ORCHESTRATOR_EXPORTS:
        value = getattr(import_module("elspeth.engine.orchestrator"), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
