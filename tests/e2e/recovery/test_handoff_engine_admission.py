"""Handoff rejects changed code before CAS and owner loss before replay."""

import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth import __version__
from elspeth.contracts import NodeType
from elspeth.contracts.checkpoint import CheckpointDraft, ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import canonical_json, canonical_json_loads
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint import CheckpointCorruptionError
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import checkpoints_table, nodes_table, runs_table
from elspeth.core.payload_ledger.admission import matches_admission_on
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.e2e.recovery.harness import (
    _DEFAULT_LEASE_SECONDS,
    _SOURCE_ROWS,
    _T0,
    _build_pipeline,
    _coord,
    _coordination_events,
    _recovery_manager,
    _resume,
    _resume_point,
    _run_to_interrupted_checkpoint,
)
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.run_payload_admission import WEB_POLICY
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.checkpoint import change_recorded_engine_version


@pytest.mark.parametrize("changed_field", ["version", "source_hash"])
def test_changed_plugin_refuses_before_resume_cas(tmp_path: Path, changed_field: str) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    point = _resume_point(crashed)
    before = _coordination_events(crashed.db, crashed.run_id)
    if changed_field == "version":
        config.transforms[0].plugin_version = "changed-implementation"
    else:
        config.transforms[0].source_file_hash = "b" * 64
    with pytest.raises(NonResumableRunError, match="implementation changed") as exc_info:
        crashed.resume_orchestrator().resume(point, config, graph, payload_store=crashed.payload_store)
    assert exc_info.value.cause is ResumeRefusalCause.PLUGIN_IMPLEMENTATION_CHANGED
    assert _coordination_events(crashed.db, crashed.run_id) == before
    assert sink.results == []


@pytest.mark.parametrize(
    ("version", "earlier_queue"),
    [("0.0.0-forged", False), (None, False), (None, True)],
    ids=["changed", "missing", "missing-with-earlier-queue"],
)
def test_engine_release_refused_before_resume_cas(tmp_path: Path, version: str | None, earlier_queue: bool) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    # Obtain a valid point before changing the evidence. The direct entry must recheck it.
    point = _resume_point(crashed)
    manifest = canonical_json_loads(crashed.factory.run_lifecycle.get_runtime_val_manifest(crashed.run_id))
    if version is None:
        manifest.pop("engine_version", None)
    else:
        manifest["engine_version"] = version
    with crashed.db.engine.begin() as conn:
        conn.execute(
            runs_table.update().where(runs_table.c.run_id == crashed.run_id).values(runtime_val_manifest_json=canonical_json(manifest))
        )
        if earlier_queue:
            changed = conn.execute(
                nodes_table.update()
                .where(
                    nodes_table.c.run_id == crashed.run_id,
                    nodes_table.c.node_type == NodeType.QUEUE,
                    nodes_table.c.plugin_version == f"engine:{__version__}",
                )
                .values(plugin_version="engine:0.0.0-earlier")
            )
            assert changed.rowcount == 1

    before = _coordination_events(crashed.db, crashed.run_id)
    orchestrator = crashed.resume_orchestrator()
    coordinator = orchestrator._resume_coordinator
    manager = orchestrator._checkpoint_manager
    assert manager is not None
    with (
        patch.object(manager, "get_latest_checkpoint", wraps=manager.get_latest_checkpoint) as latest,
        patch.object(coordinator, "_repair_resume_batches", wraps=coordinator._repair_resume_batches) as repair,
    ):
        if version is None:
            with pytest.raises(CheckpointCorruptionError, match="manifest"):
                orchestrator.resume(point, config, graph, payload_store=crashed.payload_store)
        else:
            with pytest.raises(NonResumableRunError) as exc_info:
                orchestrator.resume(point, config, graph, payload_store=crashed.payload_store)
            assert exc_info.value.cause.value == "engine_version_changed"
            assert "Restart" in exc_info.value.reason
            assert version in exc_info.value.reason
    assert _coordination_events(crashed.db, crashed.run_id) == before
    latest.assert_not_called()
    repair.assert_not_called()
    assert sink.results == []


# Causes are given by value so the module collects on trees that predate the release refusal.
@pytest.mark.parametrize(
    ("earlier_release", "expected_cause"),
    [
        pytest.param(True, "engine_version_changed", id="earlier-release"),
        pytest.param(False, "checkpoint_topology_changed", id="current-release"),
    ],
)
def test_release_precedes_stored_topology_refusal(tmp_path: Path, earlier_release: bool, expected_cause: str) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    # Keep the caller's valid point and change only the latest checkpoint's stored hash.
    point = _resume_point(crashed)
    changed_hash = "b" * 64
    with crashed.db.engine.begin() as conn:
        changed = conn.execute(
            checkpoints_table.update()
            .where(
                checkpoints_table.c.run_id == crashed.run_id,
                checkpoints_table.c.checkpoint_id == point.checkpoint.checkpoint_id,
                checkpoints_table.c.upstream_topology_hash != changed_hash,
            )
            .values(upstream_topology_hash=changed_hash)
        )
        assert changed.rowcount == 1
    if earlier_release:
        change_recorded_engine_version(crashed.db, crashed.run_id)

    before = _coordination_events(crashed.db, crashed.run_id)
    orchestrator = crashed.resume_orchestrator()
    coordinator = orchestrator._resume_coordinator
    with (
        patch.object(coordinator, "_repair_resume_batches", wraps=coordinator._repair_resume_batches) as repair,
        pytest.raises(NonResumableRunError) as exc_info,
    ):
        orchestrator.resume(point, config, graph, payload_store=crashed.payload_store)
    assert exc_info.value.cause.value == expected_cause
    assert _coordination_events(crashed.db, crashed.run_id) == before
    repair.assert_not_called()
    assert sink.results == []


def test_recorded_engine_release_resumes(tmp_path: Path) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    manifest = canonical_json_loads(crashed.factory.run_lifecycle.get_runtime_val_manifest(crashed.run_id))
    assert "engine_version" in manifest and manifest["engine_version"] == __version__
    assert _recovery_manager(crashed).can_resume(crashed.run_id, crashed.graph).can_resume
    result, _sink, _source = _resume(crashed)
    assert result.status.value == "completed"


def test_owner_guard_refusal_releases_seat_without_terminalizing(tmp_path: Path) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    orchestrator = crashed.resume_orchestrator()

    def refuse() -> None:
        raise RuntimeError("web owner replaced")

    with patch.object(orchestrator._resume_coordinator, "_repair_resume_batches") as repair:
        with pytest.raises(RuntimeError, match="web owner replaced"):
            orchestrator.resume(_resume_point(crashed), config, graph, payload_store=crashed.payload_store, pre_effect_guard=refuse)
        repair.assert_not_called()
    assert sink.results == []
    result, _resumed_sink, _ = _resume(crashed)
    assert result.status.value == "completed"


def test_checkpoint_advanced_before_cas_is_restored_under_new_authority(tmp_path: Path) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, _sink, _source = _build_pipeline(_SOURCE_ROWS)
    point = _resume_point(crashed)
    orchestrator = crashed.resume_orchestrator()
    coordinator = orchestrator._resume_coordinator
    original_acquire = coordinator._acquire_resume_leadership
    manager = orchestrator._checkpoint_manager
    assert manager is not None
    newer_sequence = point.sequence_number + 10

    def advance_then_acquire(snapshot, *, resumed_by_admitting_service):
        previous = _coord(crashed).acquire_run_leadership(
            run_id=crashed.run_id,
            worker_id="advancing-owner",
            window_seconds=_DEFAULT_LEASE_SECONDS,
            entry_point="resume",
        )
        manager.create_checkpoint(
            draft=CheckpointDraft(
                run_id=crashed.run_id,
                sequence_number=newer_sequence,
                upstream_topology_hash=point.checkpoint.full_topology_hash,
            ),
            coordination_token=previous,
        )
        _coord(crashed).release_seat(token=previous)
        return original_acquire(snapshot, resumed_by_admitting_service=resumed_by_admitting_service)

    with (
        patch.object(coordinator, "_acquire_resume_leadership", side_effect=advance_then_acquire),
        patch.object(orchestrator._checkpoints, "rebase_sequence", wraps=orchestrator._checkpoints.rebase_sequence) as rebase,
    ):
        result = orchestrator.resume(point, config, graph, payload_store=crashed.payload_store)
    assert result.status.value == "completed"
    assert rebase.call_args_list[-1].args == (newer_sequence,)


def test_fresh_run_guard_is_after_landscape_and_before_plugins() -> None:
    db = make_landscape_db()
    store = MockPayloadStore()
    factory = RecorderFactory(db, payload_store=store)
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)

    def refuse() -> None:
        run = factory.run_lifecycle.get_run("post-acquisition-refusal")
        assert run is not None
        assert run.status.value == "running"
        raise RuntimeError("web owner replaced")

    with pytest.raises(RuntimeError, match="web owner replaced"):
        Orchestrator(db).run(
            config,
            graph,
            payload_store=store,
            shutdown_event=threading.Event(),
            run_id="post-acquisition-refusal",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
            pre_effect_guard=refuse,
        )
    run = factory.run_lifecycle.get_run("post-acquisition-refusal")
    assert run is not None
    assert run.status.value == "running"
    assert sink.results == []


@pytest.mark.parametrize(
    ("failure_point", "error"),
    [
        ("RunLifecycleCoordinator._link_secret_occurrence", RuntimeError("initialization failed")),
        ("RunLifecycleCoordinator._record_preflight_results", RuntimeError("preflight recording failed")),
        ("RunHeartbeatThread", RuntimeError("heartbeat construction failed")),
        ("RunHeartbeatThread.start", RuntimeError("heartbeat start failed")),
        ("RunHeartbeatThread.start", KeyboardInterrupt("startup interrupted")),
    ],
)
def test_fresh_run_startup_failure_finalizes_and_releases(failure_point: str, error: BaseException) -> None:
    run_id = "failed-startup"
    db = make_landscape_db()
    store = MockPayloadStore()
    factory = RecorderFactory(db, payload_store=store)
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    with patch(f"elspeth.engine.orchestrator.run_lifecycle.{failure_point}", side_effect=error), pytest.raises(type(error)) as exc_info:
        Orchestrator(db).run(config, graph, run_id=run_id, payload_store=store)
    assert exc_info.value is error
    run = factory.run_lifecycle.get_run(run_id)
    assert run is not None
    assert run.status.value == "failed"
    assert factory.run_coordination.seat_holder(run_id=run_id) is None
    assert sink.results == []


def test_resume_owner_loss_after_initial_guard_does_not_terminalize(tmp_path: Path) -> None:
    crashed = _run_to_interrupted_checkpoint(tmp_path, MockClock(start=_T0))
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    checks = 0

    def check() -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            raise RuntimeError("web owner replaced after admission")

    with pytest.raises(RuntimeError, match="web owner replaced after admission"):
        crashed.resume_orchestrator().resume(
            _resume_point(crashed),
            config,
            graph,
            payload_store=crashed.payload_store,
            pre_effect_guard=check,
            check_coordination_latch=check,
        )
    run = crashed.factory.run_lifecycle.get_run(crashed.run_id)
    assert run is not None
    assert run.status.value == "running"
    assert sink.results == []
    result, _, _ = _resume(crashed)
    assert result.status.value == "completed"


def test_prepared_permit_restarts_after_graph_registration_interrupt(tmp_path: Path) -> None:
    db = make_landscape_db()
    binding = RunStartPermitBinding("prepared-retry", "permit-1", 1, "a" * 64)
    stage = stage_for_permit(db, root=tmp_path / "payloads", permit=binding, policy=WEB_POLICY)
    payload = stage.admission
    store = stage.store
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)
    original = Orchestrator(db)
    register = original._register_graph_nodes_and_edges

    def crash_after_graph(
        factory: RecorderFactory, run_id: str, config: PipelineConfig, graph: ExecutionGraph, coordination_token: CoordinationToken
    ) -> None:
        register(factory, run_id, config, graph, coordination_token)
        raise KeyboardInterrupt("interrupted after graph registration")

    kwargs = {
        "payload_store": store,
        "payload_context": stage,
        "initiated_by_user_id": WEB_POLICY.read_user_id,
        "auth_provider_type": WEB_POLICY.read_auth_provider_type,
        "shutdown_event": threading.Event(),
        "run_id": binding.run_id,
        "run_start_permit": binding,
        "openrouter_catalog_sha256": "0" * 64,
        "openrouter_catalog_source": "bundled",
    }
    with patch.object(original, "_register_graph_nodes_and_edges", side_effect=crash_after_graph), pytest.raises(KeyboardInterrupt):
        original.run(config, graph, **kwargs)
    admission = RunStartAdmissionRepository(db).observe(binding)
    assert admission is not None
    assert admission.state is RunStartAdmissionState.PREPARED
    with db.engine.connect() as conn:
        assert matches_admission_on(conn, run_id=binding.run_id, admission=payload, permit=binding)
    assert sink.results == []
    factory = RecorderFactory(db, payload_store=store)
    assert factory.run_coordination.seat_holder(run_id=binding.run_id) is None
    failed = factory.run_lifecycle.get_run(binding.run_id)
    assert failed is not None and failed.status is RunStatus.FAILED and failed.completed_at is not None
    fresh_config, fresh_graph, fresh_sink, _ = _build_pipeline(_SOURCE_ROWS)
    # Web restaging refuses a failed run. The engine still holds its original admission.
    with pytest.raises(PayloadAdmissionError, match="Web permit does not authorize restarting this RUN"):
        stage_for_permit(db, root=payload.binding.root, permit=binding, policy=WEB_POLICY)
    retry = RunPayloadContext.from_admission(db, admission=payload, permit=binding, policy=WEB_POLICY)
    assert retry.admission == payload
    kwargs.update(payload_context=retry, payload_store=retry.store)
    result = Orchestrator(db).run(fresh_config, fresh_graph, **kwargs)
    assert result.status.value == "completed"
    assert len(fresh_sink.results) == len(_SOURCE_ROWS)
    with db.engine.connect() as conn:
        assert matches_admission_on(conn, run_id=binding.run_id, admission=payload, permit=binding)

    events_before_retry = _coordination_events(db, binding.run_id)
    duplicate_config, duplicate_graph, duplicate_sink, _ = _build_pipeline(_SOURCE_ROWS)
    with pytest.raises(NonResumableRunError, match="first-effect boundary") as exc_info:
        Orchestrator(db).run(duplicate_config, duplicate_graph, **kwargs)
    assert exc_info.value.cause is ResumeRefusalCause.FIRST_EFFECT_BOUNDARY_CROSSED
    assert duplicate_sink.results == []
    assert _coordination_events(db, binding.run_id) == events_before_retry


def test_duplicate_prepared_dispatch_does_not_borrow_live_leader_token(tmp_path: Path) -> None:
    db = make_landscape_db()
    binding = RunStartPermitBinding("prepared-contended", "permit-1", 1, "a" * 64)
    stage = stage_for_permit(db, root=tmp_path / "payloads", permit=binding, policy=WEB_POLICY)
    store = stage.store
    config, graph, sink, _source = _build_pipeline(_SOURCE_ROWS)

    def race_dispatch() -> None:
        competitor_config, competitor_graph, competitor_sink, _ = _build_pipeline(_SOURCE_ROWS)
        before = _coordination_events(db, binding.run_id)
        with pytest.raises(NonResumableRunError, match="leadership is held"):
            Orchestrator(db).run(
                competitor_config,
                competitor_graph,
                payload_store=store,
                payload_context=stage,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                shutdown_event=threading.Event(),
                run_start_permit=binding,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        assert _coordination_events(db, binding.run_id) == before
        assert competitor_sink.results == []

    result = Orchestrator(db).run(
        config,
        graph,
        payload_store=store,
        payload_context=stage,
        initiated_by_user_id=WEB_POLICY.read_user_id,
        auth_provider_type=WEB_POLICY.read_auth_provider_type,
        shutdown_event=threading.Event(),
        run_start_permit=binding,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
        pre_effect_guard=race_dispatch,
    )
    assert result.status.value == "completed"
    assert len(sink.results) == len(_SOURCE_ROWS)
