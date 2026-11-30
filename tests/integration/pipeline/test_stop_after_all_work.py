"""A stop that arrives after every row is decided does not change the run's status.

Nothing is left to cancel at that point, so the run is stamped with the
status its audit record derives, on a fresh run and on a resume alike.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.schema import runs_table
from elspeth.engine.orchestrator import resume as resume_module
from elspeth.engine.orchestrator import run_lifecycle
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline.test_barrier_hold_payload import build_pipeline
from tests.integration.pipeline.test_resume_cancellation_backlog import _BODY, _EXPANSION, _BacklogFault

_PIPELINE = _BODY.replace("EXPANSION", _EXPANSION).replace("DESTINATION", "out")
_ROWS = [{"id": 1, "items": [1, 2, 3]}]


def _stop_once_status_is_derived(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, original: Callable[..., Any], event: threading.Event
) -> list[RunStatus]:
    """Request the stop at the moment the terminal status has been derived from the audit."""
    derived: list[RunStatus] = []

    def derive_then_stop(*args: Any, **kwargs: Any) -> Any:
        status, counters = original(*args, **kwargs)
        derived.append(status)
        event.set()
        return status, counters

    monkeypatch.setattr(module, name, derive_then_stop)
    return derived


def _recorded_status(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(runs_table.c.status)).scalar_one())


def test_stop_after_all_work_on_a_fresh_run_stamps_the_derived_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()
    derived = _stop_once_status_is_derived(
        monkeypatch, run_lifecycle, "derive_terminal_status_from_audit", run_lifecycle.derive_terminal_status_from_audit, event
    )
    catalog_sha256, catalog_source = env["catalog"]

    result = env["orchestrator"].run(
        env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        openrouter_catalog_sha256=catalog_sha256,
        openrouter_catalog_source=catalog_source,
        shutdown_event=event,
    )

    assert event.is_set()
    assert derived == [RunStatus.COMPLETED]
    assert result.status is RunStatus.COMPLETED
    assert _recorded_status(env) == RunStatus.COMPLETED.value


def test_stop_after_all_work_on_a_resume_stamps_the_derived_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)

    def fault(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        raise _BacklogFault("fault after expansion")

    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(ValueTransform, "process", fault)
        with pytest.raises(_BacklogFault):
            catalog_sha256, catalog_source = env["catalog"]
            env["orchestrator"].run(
                env["config"],
                graph=env["graph"],
                settings=env["settings"],
                payload_store=env["payload_store"],
                openrouter_catalog_sha256=catalog_sha256,
                openrouter_catalog_source=catalog_source,
            )
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    event = threading.Event()
    derived = _stop_once_status_is_derived(
        monkeypatch,
        resume_module,
        "derive_resume_terminal_status_from_audit",
        resume_module.derive_resume_terminal_status_from_audit,
        event,
    )

    result = env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
    )

    assert event.is_set()
    assert derived == [RunStatus.COMPLETED]
    assert result.status is RunStatus.COMPLETED
    assert _recorded_status(env) == RunStatus.COMPLETED.value
