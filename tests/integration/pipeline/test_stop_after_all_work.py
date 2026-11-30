"""A stop that arrives after every row is decided does not change the run's status.

Nothing is left to cancel at that point, so the run is stamped with the
status its audit record derives, on a fresh run and on a resume alike. A stop
that leaves a claim undecided still ends the run INTERRUPTED: the drain
records the work it left, and the sink handoff raises on that record.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import runs_table, token_outcomes_table, token_work_items_table
from elspeth.engine.orchestrator import resume as resume_module
from elspeth.engine.orchestrator import run_lifecycle, source_iteration
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_barrier_hold_payload as barrier_hold_payload
from tests.integration.pipeline.test_barrier_hold_payload import build_pipeline, run_pipeline
from tests.integration.pipeline.test_resume_cancellation_backlog import _BODY, _EXPANSION, _BacklogFault

_PIPELINE = _BODY.replace("EXPANSION", _EXPANSION).replace("DESTINATION", "out")
_ROWS = [{"id": 1, "items": [1, 2, 3]}]


def _stop_as_the_success_ceremony_begins(
    monkeypatch: pytest.MonkeyPatch, module: Any, original: Callable[..., None], event: threading.Event
) -> list[str]:
    """Request the stop at the settled-groups check that opens the success ceremony.

    That check runs once per run, after the last row is decided and written
    and before the terminal status is derived and stamped.
    """
    calls: list[str] = []

    def check_then_stop(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        calls.append("settled")
        event.set()

    monkeypatch.setattr(module, "assert_bound_groups_settled_from_audit", check_then_stop)
    return calls


def _recorded_status(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(runs_table.c.status)).scalar_one())


def test_stop_after_all_work_on_a_fresh_run_stamps_the_derived_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()
    calls = _stop_as_the_success_ceremony_begins(monkeypatch, run_lifecycle, run_lifecycle.assert_bound_groups_settled_from_audit, event)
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
    assert calls == ["settled"]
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
    calls = _stop_as_the_success_ceremony_begins(monkeypatch, resume_module, resume_module.assert_bound_groups_settled_from_audit, event)

    result = env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
    )

    assert event.is_set()
    assert calls == ["settled"]
    assert result.status is RunStatus.COMPLETED
    assert _recorded_status(env) == RunStatus.COMPLETED.value


def _stop_at_the_first_claim(monkeypatch: pytest.MonkeyPatch, event: threading.Event) -> None:
    """Request the stop as the scheduler hands out a claim, so that claim starts nothing."""
    original = TokenSchedulerRepository.claim_ready

    def claim_then_stop(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        claim = original(self, **kwargs)
        if claim is not None:
            event.set()
        return claim

    monkeypatch.setattr(TokenSchedulerRepository, "claim_ready", claim_then_stop)


def _undecided_claims(env: dict[str, Any]) -> list[str]:
    """Tokens whose work item was handed back (FAILED) and that have no completed outcome."""
    with env["db"].connection() as conn:
        decided = select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)
        return [
            str(token_id)
            for (token_id,) in conn.execute(
                select(token_work_items_table.c.token_id)
                .where(token_work_items_table.c.status == "failed")
                .where(token_work_items_table.c.token_id.not_in(decided))
            )
        ]


def test_stop_that_leaves_a_claim_undecided_on_a_fresh_run_ends_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()
    _stop_at_the_first_claim(monkeypatch, event)
    catalog_sha256, catalog_source = env["catalog"]

    with pytest.raises(GracefulShutdownError):
        env["orchestrator"].run(
            env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
            shutdown_event=event,
        )

    assert len(_undecided_claims(env)) == 1
    assert _recorded_status(env) == RunStatus.INTERRUPTED.value


def test_stop_that_leaves_a_claim_undecided_on_a_resume_ends_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    _stop_at_the_first_claim(monkeypatch, event)

    with pytest.raises(GracefulShutdownError):
        env["orchestrator"].resume(
            resume_point=recovery.get_resume_point(run_id, env["graph"]),
            config=env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            shutdown_event=event,
        )

    assert len(_undecided_claims(env)) == 1
    assert _recorded_status(env) == RunStatus.INTERRUPTED.value


def _stop_as_the_sink_handoff_begins(monkeypatch: pytest.MonkeyPatch, event: threading.Event) -> None:
    """Request the stop after the last drain, as the decided rows are handed to the sinks."""
    original = SinkFlushCoordinator.flush_and_write_sinks

    def stop_then_write(self: SinkFlushCoordinator, *args: Any, **kwargs: Any) -> None:
        event.set()
        original(self, *args, **kwargs)

    monkeypatch.setattr(SinkFlushCoordinator, "flush_and_write_sinks", stop_then_write)


def _stop_as_the_work_loop_returns(monkeypatch: pytest.MonkeyPatch, event: threading.Event, path: str) -> None:
    """Request the stop after the last drain and end-of-input pass, before the orchestrator reads the loop's result."""
    if path == "fresh":
        original_source_loop = SourceIterationDriver.run_main_processing_loop

        def source_loop_then_stop(self: SourceIterationDriver, *args: Any, **kwargs: Any) -> Any:
            result = original_source_loop(self, *args, **kwargs)
            event.set()
            return result

        monkeypatch.setattr(SourceIterationDriver, "run_main_processing_loop", source_loop_then_stop)
    else:
        original_resume_loop = resume_module.run_resume_processing_loop

        def resume_loop_then_stop(*args: Any, **kwargs: Any) -> bool:
            result = original_resume_loop(*args, **kwargs)
            event.set()
            return result

        monkeypatch.setattr(resume_module, "run_resume_processing_loop", resume_loop_then_stop)


def _fail_first_run(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def fault(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        raise _BacklogFault("fault after expansion")

    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(ValueTransform, "process", fault)
        with pytest.raises(_BacklogFault):
            run_pipeline(env)


def _resume_with(env: dict[str, Any], event: threading.Event) -> Any:
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    return env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
    )


@pytest.mark.parametrize("point", ["work-loop-returns", "sink-handoff-begins"])
@pytest.mark.parametrize("path", ["fresh", "resume"])
def test_stop_after_the_last_drain_with_nothing_undecided_stamps_the_derived_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, point: str
) -> None:
    """The stop lands after the last drain and before the sink handoff's own check; it prevented nothing."""

    def plant_stop(event: threading.Event) -> None:
        if point == "work-loop-returns":
            _stop_as_the_work_loop_returns(monkeypatch, event, path)
        else:
            _stop_as_the_sink_handoff_begins(monkeypatch, event)

    control = build_pipeline(tmp_path / "control", _PIPELINE, _ROWS)
    assert run_pipeline(control).status is RunStatus.COMPLETED
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()
    if path == "fresh":
        plant_stop(event)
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
    else:
        _fail_first_run(env, monkeypatch)
        plant_stop(event)
        result = _resume_with(env, event)

    assert event.is_set()
    assert result.status is RunStatus.COMPLETED
    assert _recorded_status(env) == RunStatus.COMPLETED.value
    assert _undecided_claims(env) == []
    assert env["output_path"].read_text() == control["output_path"].read_text()


def _blocked_rows(env: dict[str, Any]) -> int:
    with env["db"].connection() as conn:
        return len(conn.execute(select(token_work_items_table.c.token_id).where(token_work_items_table.c.status == "blocked")).all())


@pytest.mark.parametrize("path", ["fresh", "resume"])
def test_stop_as_the_end_of_input_pass_begins_with_rows_buffered_ends_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The buffered batch is owed its end-of-input flush; the stop cuts the pass, so the run is interrupted."""
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()

    def fault_before_the_pass(**kwargs: Any) -> None:
        raise _BacklogFault("fault before the end-of-input pass")

    def stop_then_pass(module: Any, original: Callable[..., None]) -> None:
        def stop_first(**kwargs: Any) -> None:
            event.set()
            original(**kwargs)

        monkeypatch.setattr(module, "run_end_of_input_barrier_flush", stop_first)

    if path == "fresh":
        stop_then_pass(source_iteration, source_iteration.run_end_of_input_barrier_flush)
        catalog_sha256, catalog_source = env["catalog"]
        with pytest.raises(GracefulShutdownError):
            env["orchestrator"].run(
                env["config"],
                graph=env["graph"],
                settings=env["settings"],
                payload_store=env["payload_store"],
                openrouter_catalog_sha256=catalog_sha256,
                openrouter_catalog_source=catalog_source,
                shutdown_event=event,
            )
    else:
        with monkeypatch.context() as fault_patch:
            fault_patch.setattr(source_iteration, "run_end_of_input_barrier_flush", fault_before_the_pass)
            with pytest.raises(_BacklogFault):
                run_pipeline(env)
        stop_then_pass(resume_module, resume_module.run_end_of_input_barrier_flush)
        with pytest.raises(GracefulShutdownError):
            _resume_with(env, event)

    assert _blocked_rows(env) == 1
    assert _recorded_status(env) == RunStatus.INTERRUPTED.value


@pytest.mark.parametrize("path", ["fresh", "resume"])
def test_stop_inside_the_last_transform_fails_that_row_and_stamps_the_derived_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The stop cuts the last row's transform. That row fails with the stop as its reason and nothing is
    left to run, so the run ends with its derived status and needs no resume."""
    env = build_pipeline(tmp_path, _PIPELINE, _ROWS)
    event = threading.Event()
    original = ValueTransform.process
    calls: list[int] = []

    def stop_inside_the_last_row(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        calls.append(row["item"])
        if len(calls) == len(_ROWS[-1]["items"]):
            event.set()
            raise InterruptedError("stop requested inside the transform")
        return original(self, row, ctx)

    if path == "resume":
        _fail_first_run(env, monkeypatch)
    monkeypatch.setattr(ValueTransform, "process", stop_inside_the_last_row)
    if path == "fresh":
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
    else:
        result = _resume_with(env, event)

    assert event.is_set()
    assert len(calls) == len(_ROWS[-1]["items"])
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert _recorded_status(env) == RunStatus.COMPLETED_WITH_FAILURES.value
    assert _undecided_claims(env) == []
    assert len(env["output_path"].read_text().splitlines()) == len(_ROWS[-1]["items"]) - 1


_UNREAD_ROWS_PIPELINE = """
transforms:
  - name: lift
    plugin: value_transform
    input: buffered
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: n
          expression: "row['item'] * 10"
"""


def test_stop_inside_the_last_unread_source_row_on_a_resume_stamps_the_derived_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume replays the source rows the first run never read. A stop that lands while the last of
    them is running leaves nothing behind, so the resume ends with the status its audit record derives."""
    monkeypatch.setattr(
        barrier_hold_payload,
        "_SOURCE_AND_SINK",
        barrier_hold_payload._SOURCE_AND_SINK.replace("      format: jsonl\n", "      format: jsonl\n      snapshot_for_resume: true\n", 1),
    )
    rows = [{"id": item, "item": item} for item in (1, 2, 3)]
    original_process = ValueTransform.process

    def finished(root: Path, stop_inside_the_last_row: bool) -> tuple[dict[str, Any], Any, list[int]]:
        env = build_pipeline(root, _UNREAD_ROWS_PIPELINE, rows)
        _fail_first_run(env, monkeypatch)
        event = threading.Event()
        seen: list[int] = []

        def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
            result = original_process(self, row, ctx)
            seen.append(row["item"])
            if stop_inside_the_last_row and len(seen) == len(rows):
                event.set()
            return result

        with monkeypatch.context() as patcher:
            patcher.setattr(ValueTransform, "process", process)
            result = _resume_with(env, event)
        return env, result, seen

    control_env, control, control_seen = finished(tmp_path / "control", False)
    assert sorted(control_seen) == [1, 2, 3]
    assert control.status is RunStatus.COMPLETED

    env, stopped, seen = finished(tmp_path / "stopped", True)

    assert sorted(seen) == [1, 2, 3]
    assert stopped.status is RunStatus.COMPLETED
    assert _recorded_status(env) == _recorded_status(control_env)
    assert len(env["output_path"].read_text().splitlines()) == 3
