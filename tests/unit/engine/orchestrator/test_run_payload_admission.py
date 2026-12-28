"""The engine must earn a fresh leader fence on every run admission."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from threading import enumerate as living_threads
from time import monotonic, sleep, tzset
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from sqlalchemy import Insert, event, select
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.audit import Checkpoint
from elspeth.contracts.checkpoint import ResumePoint
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipLost
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.events import RunStarted
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError, PayloadRunMode
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import PayloadStore
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import ElspethSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.events import EventBus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import (
    payload_uses_table,
    run_coordination_table,
    runs_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, run_lifecycle
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.run_state import GraphArtifacts
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sources.csv_source import CSVSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.landscape import make_factory
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.run_payload_admission import WEB_POLICY, finish_run, promoted, staged
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.payload_writes import owner_uses

_RUN = "engine-admission"
_PERMIT = RunStartPermitBinding(_RUN, "first", 2, "f" * 64)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'runs.db'}") as db:
        yield db


def _pipeline() -> tuple[PipelineConfig, ExecutionGraph]:
    source, _, sinks, graph = build_linear_pipeline([{"id": 1}])
    return PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"default": as_sink(sinks["default"])}), graph


def _initialize(
    db: LandscapeDB,
    context: RunPayloadContext,
    *,
    permit: RunStartPermitBinding | None = _PERMIT,
    event_bus: EventBus | None = None,
) -> tuple[RecorderFactory, CoordinationToken]:
    config, _ = _pipeline()
    factory, run, token = Orchestrator(db, event_bus=event_bus)._initialize_database_phase(
        config,
        context.store,
        None,
        run_start_permit=permit,
        payload_context=context,
        initiated_by_user_id=context.store.policy.read_user_id,
        auth_provider_type=context.store.policy.read_auth_provider_type,
        openrouter_catalog_sha256="a" * 64,
        openrouter_catalog_source="bundled",
        answered_beats=AnsweredBeats(),
    )
    assert run.run_id == token.run_id == _RUN
    return factory, token


def test_first_admission_publishes_exact_staged_receipts_and_rebinds_prepared_restart(db: LandscapeDB, tmp_path: Path) -> None:
    context = staged(db, tmp_path, run_id=_RUN, permit=_PERMIT)
    content = b"header attachment"
    association = PayloadAssociation("attachment", sha256(content).hexdigest(), True)
    context.store.store_as(content, field_name="attachment", critical=True)
    admission = context.admission
    assert admission.inputs == (association,)
    with pytest.raises(RunLeadershipLostError):
        context.activate(token=CoordinationToken(_RUN, "unseated", 1))
    assert not owner_uses(db, "RUN", _RUN)
    initial, first = _initialize(db, context)
    assert first.leader_epoch == 1
    assert isinstance(initial.payload_store, RunPayloadStore)
    assert initial.payload_store.authority.token == first
    assert initial.payload_store.binding == admission.binding
    assert initial.payload_store.retrieve(association.sha256) == b"header attachment"
    with db.read_only_connection() as conn:
        header = conn.execute(select(runs_table)).one()
        assert header.payload_mode == PayloadRunMode.RUNNABLE
        assert json.loads(header.payload_inputs_json)[2] == [["attachment", association.sha256, True]]
        assert header.payload_admission_hash == admission.fingerprint()
    expected = {(admission.binding.namespace, "RUN", _RUN, p, "", association.sha256) for p in ("CONTENT", "SUPPLIED")}
    assert owner_uses(db, "RUN", _RUN) == expected
    with pytest.raises(NonResumableRunError, match="leadership is held"):
        _initialize(db, context)
    current = initial.run_coordination.seat_holder(run_id=_RUN)
    assert current is not None and current.leader_worker_id == first.worker_id
    initial.run_coordination.release_seat(token=first)
    with pytest.raises(PayloadAdmissionError, match="original admission permit"):
        RunPayloadContext.from_admission(db, admission=admission, permit=replace(_PERMIT, permit_epoch=3))
    with pytest.raises(PayloadAdmissionError):
        RunPayloadContext.from_admission(db, admission=replace(admission, inputs=()), permit=_PERMIT)
    context = stage_for_permit(db, root=admission.binding.root, permit=_PERMIT, policy=WEB_POLICY)
    assert context.admission == admission
    assert initial.run_coordination.seat_holder(run_id=_RUN) is None
    restart, second = _initialize(db, context)
    assert second.leader_epoch == 2
    assert second.worker_id != first.worker_id
    assert restart.payload_store is not initial.payload_store
    assert isinstance(restart.payload_store, RunPayloadStore)
    assert restart.payload_store.authority.token == second
    assert restart.payload_store.binding == admission.binding
    assert restart.payload_store.retrieve(association.sha256) == b"header attachment"
    assert owner_uses(db, "RUN", _RUN) == expected
    restart.run_coordination.release_seat(token=second)


def test_prepared_restart_reports_the_stored_start_as_the_same_instant(
    db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restart reads its start time back from SQLite, which returns it without a zone."""
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    tzset()
    try:
        admission = staged(db, tmp_path, run_id=_RUN, permit=_PERMIT)
        first_bus, second_bus = EventBus(), EventBus()
        started: list[RunStarted] = []
        for bus in (first_bus, second_bus):
            bus.subscribe(RunStarted, started.append)
        initial, first = _initialize(db, admission, event_bus=first_bus)
        initial.run_coordination.release_seat(token=first)
        restart, second = _initialize(db, admission, event_bus=second_bus)
        restart.run_coordination.release_seat(token=second)
        instants = [event.timestamp.timestamp() for event in started]
    finally:
        monkeypatch.undo()
        tzset()

    assert len(instants) == 2
    assert instants[0] == instants[1]


def test_exact_no_permit_retry_cannot_borrow_a_committed_seat(db: LandscapeDB, tmp_path: Path) -> None:
    admission = staged(db, tmp_path, run_id=_RUN)
    fingerprint = admission.admission.fingerprint()
    factory, first = _initialize(db, admission, permit=None)
    with db.read_only_connection() as conn:
        header = conn.execute(select(runs_table)).one()
        assert json.loads(header.payload_inputs_json)[2] == []
        assert header.payload_admission_hash == fingerprint
    assert owner_uses(db, "RUN", _RUN) == set()
    with pytest.raises(PayloadAdmissionError, match="already committed"):
        _initialize(db, admission, permit=None)
    current = factory.run_coordination.seat_holder(run_id=_RUN)
    assert current is not None and current.leader_worker_id == first.worker_id
    factory.run_coordination.release_seat(token=first)
    with pytest.raises(PayloadAdmissionError, match="already committed"):
        _initialize(db, admission, permit=None)
    assert factory.run_coordination.seat_holder(run_id=_RUN) is None


def test_exact_header_after_commit_reply_loss_still_requires_own_seat(
    db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admission = staged(db, tmp_path, run_id=_RUN)
    fingerprint = admission.admission.fingerprint()
    commit = db.engine.dialect.do_commit
    lost = False
    inserted = False

    def observe_header_insert(_conn: object, statement: object, *_args: object) -> None:
        nonlocal inserted
        if isinstance(statement, Insert) and statement.table is runs_table:
            inserted = True

    def lose_reply_once(raw: DBAPIConnection) -> None:
        nonlocal lost
        commit(raw)
        if inserted and not lost:
            lost = True
            raise DBAPIError(None, None, ConnectionResetError(), connection_invalidated=True)

    monkeypatch.setattr(db.engine.dialect, "do_commit", lose_reply_once)
    event.listen(db.engine, "after_execute", observe_header_insert)
    try:
        factory, leader = _initialize(db, admission, permit=None)
    finally:
        event.remove(db.engine, "after_execute", observe_header_insert)
    assert inserted and lost
    with db.read_only_connection() as conn:
        assert conn.execute(select(run_coordination_table.c.leader_worker_id)).scalar_one() == leader.worker_id
        assert conn.execute(select(runs_table.c.payload_admission_hash)).scalar_one() == fingerprint
    factory.run_coordination.release_seat(token=leader)


def test_wrong_run_id_refuses_before_preflight_and_no_header_is_published(db: LandscapeDB, tmp_path: Path) -> None:
    admission = staged(db, tmp_path, run_id=_RUN, permit=_PERMIT)
    orchestrator = Orchestrator(db)
    config, graph = _pipeline()
    with (
        patch.object(orchestrator._run_mode_admissions, "admit", side_effect=AssertionError("preflight was entered")),
        pytest.raises(PayloadAdmissionError),
    ):
        orchestrator.run(
            config,
            graph,
            payload_store=admission.store,
            run_id="another",
            run_start_permit=_PERMIT,
            payload_context=admission,
        )
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table)).first() is None


def test_executing_permit_requires_checkpoint_resume_without_new_seat(db: LandscapeDB, tmp_path: Path) -> None:
    admission = staged(db, tmp_path, run_id=_RUN, permit=_PERMIT)
    factory, first = _initialize(db, admission)
    permits = RunStartAdmissionRepository(db)
    permits.mark_executing(_PERMIT, coordination_token=first)
    state = permits.observe(_PERMIT)
    assert state is not None and state.state is RunStartAdmissionState.EXECUTING
    factory.run_coordination.release_seat(token=first)
    with pytest.raises(NonResumableRunError, match="first-effect boundary"):
        _initialize(db, admission)
    assert factory.run_coordination.seat_holder(run_id=_RUN) is None


def test_audit_only_is_explicit_and_never_usable_with_permit_or_filesystem(db: LandscapeDB, tmp_path: Path) -> None:
    for store, permit in (
        (FilesystemPayloadStore(tmp_path / "bare"), None),
        (MockPayloadStore(), _PERMIT),
        (create_autospec(PayloadStore, instance=True), None),
    ):
        config, graph = _pipeline()
        with pytest.raises(PayloadAdmissionError):
            Orchestrator(db).run(
                config,
                graph,
                payload_store=store,
                run_start_permit=permit,
                payload_admission=AuditOnlyAdmission(),
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
                shutdown_event=Event(),
            )
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table)).first() is None
    config, graph = _pipeline()
    result = Orchestrator(db).run(
        config,
        graph,
        payload_store=MockPayloadStore(),
        payload_admission=AuditOnlyAdmission(),
        run_id=_RUN,
        openrouter_catalog_sha256="b" * 64,
        openrouter_catalog_source="bundled",
        shutdown_event=Event(),
    )
    assert result.run_id == _RUN
    with db.read_only_connection() as conn:
        row = conn.execute(select(runs_table)).one()
        assert row.payload_mode == PayloadRunMode.AUDIT_ONLY
        assert row.payload_inputs_json is None and row.payload_namespace is None and row.payload_admission_hash is None


def test_staged_activation_switches_handles_at_the_registered_graph_boundary(db: LandscapeDB, tmp_path: Path) -> None:
    context = stage_for_permit(db, root=tmp_path / "payload", permit=_PERMIT, policy=WEB_POLICY)
    config, graph = _pipeline()
    orchestrator = Orchestrator(db)
    staged = context.store
    seen: list[tuple[RunStartAdmissionState, RunPayloadStore]] = []
    register = orchestrator._register_graph_nodes_and_edges

    def record(factory: RecorderFactory, store: object) -> None:
        state = RunStartAdmissionRepository(db).observe(_PERMIT)
        assert state is not None
        assert isinstance(store, RunPayloadStore)
        assert store is factory.payload_store
        assert store.binding == staged.binding and store.run_id == staged.run_id
        seen.append((state.state, store))

    def before_graph(
        factory: RecorderFactory, run_id: str, config: PipelineConfig, graph: ExecutionGraph, coordination_token: CoordinationToken
    ) -> GraphArtifacts:
        record(factory, factory.payload_store)
        return register(factory, run_id, config, graph, coordination_token)

    class AtFirstEffect(Exception):
        pass

    def at_first_effect(
        factory: RecorderFactory,
        _run_id: str,
        _config: PipelineConfig,
        _graph: ExecutionGraph,
        _settings: object,
        _artifacts: GraphArtifacts,
        payload_store: PayloadStore,
        **_kwargs: object,
    ) -> None:
        record(factory, payload_store)
        raise AtFirstEffect

    with (
        patch.object(orchestrator, "_register_graph_nodes_and_edges", side_effect=before_graph),
        patch.object(orchestrator._context_factory, "initialize_run_context", side_effect=at_first_effect),
        pytest.raises(AtFirstEffect),
    ):
        orchestrator.run(
            config,
            graph,
            payload_store=staged,
            payload_context=context,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            run_start_permit=_PERMIT,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
            shutdown_event=Event(),
        )
    assert [state for state, _ in seen] == [RunStartAdmissionState.PREPARED, RunStartAdmissionState.EXECUTING]
    prepared, executing = (store for _, store in seen)
    assert prepared is not executing and executing is not staged and prepared is not staged
    assert prepared.authority.token is not None and prepared.authority.token == executing.authority.token
    assert staged.authority.token is None
    assert isinstance(prepared.dependencies, PayloadDependencyPlan)
    assert prepared.dependencies is executing.dependencies
    assert prepared.dependencies == PayloadDependencyPlan.from_graph(graph)


def _completed_source(db: LandscapeDB, root: Path) -> str:
    source = RunPayloadContext.stage(db, root=root, run_id="origin")
    key = source.store.store_as(b"source input", field_name="source_only", critical=True)
    finish_run(source.activate(token=promoted(source)))
    return key


@pytest.mark.parametrize("provided,error", [(False, PayloadAdmissionError), (False, PayloadCommitUnknown), (True, PayloadAdmissionError)])
def test_start_failure_before_header_has_no_membership(db: LandscapeDB, tmp_path: Path, provided: bool, error: type[Exception]) -> None:
    root = tmp_path / "payload"
    context = RunPayloadContext.stage(db, root=root, run_id=_RUN) if provided else None
    orchestrator = Orchestrator(db)
    config, graph = _pipeline()
    with (
        patch.object(orchestrator, "_initialize_database_phase", side_effect=error("controlled")) as begin,
        patch("elspeth.engine.orchestrator.run_lifecycle.generate_id", return_value=_RUN) as generate,
        pytest.raises(error, match="controlled"),
    ):
        orchestrator.run(
            config,
            graph,
            payload_store=FilesystemPayloadStore(root) if context is None else context.store,
            payload_context=context,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
        )
    assert generate.call_count == (0 if provided else 1)
    assert begin.call_args.kwargs["run_id"] == _RUN
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table)).first() is None
        assert not conn.execute(select(payload_uses_table)).all()


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_prepared_nonlive_restart_hydrates_under_new_seat(db: LandscapeDB, tmp_path: Path, mode: RunMode) -> None:
    root = tmp_path / "payload"
    key = _completed_source(db, root)
    settings = ElspethSettings(
        sources={"primary": {"plugin": "csv", "on_success": "out"}},
        sinks={"out": {"plugin": "csv", "on_write_failure": "discard"}},
        run_mode=mode,
        replay_from="origin",
        concurrency={"max_workers": 1},
    )
    config = PipelineConfig(
        sources={
            "primary": as_source(
                CSVSource({"path": str(tmp_path / "in.csv"), "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
            )
        },
        transforms=[],
        sinks={"out": as_sink(CSVSink({"path": str(tmp_path / "out.csv"), "schema": {"mode": "observed"}}))},
        config={"run_mode": mode.value, "replay_from": "origin"},
    )
    graph = ExecutionGraph.from_plugin_instances(sources=config.sources, source_settings_map=settings.sources, sinks=config.sinks)
    orchestrator = Orchestrator(db)
    policy = replace(WEB_POLICY, read_content_hashes=frozenset({key}))
    context = RunPayloadContext.stage(db, root=root, run_id=_RUN, permit=_PERMIT, source_run_id="origin", policy=policy)
    hydration_epochs: list[int | None] = []

    class BeforeEffect(Exception):
        pass

    def read_source(factory: LandscapeReadRepositories, source_run_id: str, _sources: object, *, source_store: PayloadStore) -> None:
        assert source_run_id == "origin"
        assert isinstance(source_store, RunPayloadStore)
        assert source_store.source_run_id == source_run_id
        assert factory.payload_store is not None
        assert factory.payload_store.retrieve(key) == b"source input"
        leader = make_factory(db).run_coordination.seat_holder(run_id=_RUN)
        if leader is None:
            assert source_store.authority.token is None
        else:
            assert source_store.authority.token is not None
            assert source_store.authority.token.leader_epoch == leader.leader_epoch
        hydration_epochs.append(None if leader is None else leader.leader_epoch)

    guards = 0

    def stop_after_activation() -> None:
        nonlocal guards
        guards += 1
        if guards == 2:
            raise BeforeEffect

    for _ in range(2):
        guards = 0
        with (
            patch("elspeth.engine.orchestrator.run_lifecycle.prepare_audited_sources", side_effect=read_source),
            pytest.raises(BeforeEffect),
        ):
            orchestrator.run(
                config,
                graph,
                settings,
                payload_store=context.store,
                payload_context=context,
                initiated_by_user_id=policy.read_user_id,
                auth_provider_type=policy.read_auth_provider_type,
                run_start_permit=_PERMIT,
                pre_effect_guard=stop_after_activation,
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
            )
        assert owner_uses(db, "RUN", _RUN) == {(context.store.binding.namespace, "RUN", _RUN, "CONTENT", "", key)}
        context = stage_for_permit(db, root=root, permit=_PERMIT, policy=policy)
        assert make_factory(db).run_coordination.seat_holder(run_id=_RUN) is None
    assert hydration_epochs == [None, 2]


def test_direct_database_refusal_leaves_no_header(db: LandscapeDB, tmp_path: Path) -> None:
    config, _ = _pipeline()
    with pytest.raises(AuditIntegrityError, match="openrouter_catalog_sha256"):
        Orchestrator(db)._initialize_database_phase(
            config,
            FilesystemPayloadStore(tmp_path / "payload"),
            None,
            run_id=_RUN,
            openrouter_catalog_sha256="invalid",
            openrouter_catalog_source="bundled",
            answered_beats=AnsweredBeats(),
        )
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table)).first() is None
        assert conn.scalar(select(payload_uses_table.c.digest)) is None


def test_definite_post_header_error_keeps_header_and_releases_seat(db: LandscapeDB, tmp_path: Path) -> None:
    config, graph = _pipeline()
    orchestrator = Orchestrator(db)

    def stop() -> None:
        raise PayloadAdmissionError("after promotion")

    with (
        pytest.raises(PayloadAdmissionError, match="after promotion"),
    ):
        orchestrator.run(
            config,
            graph,
            payload_store=FilesystemPayloadStore(tmp_path / "payload"),
            run_id=_RUN,
            pre_effect_guard=stop,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
        )
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table.c.payload_mode)).scalar_one() == PayloadRunMode.RUNNABLE
        assert json.loads(conn.execute(select(runs_table.c.payload_inputs_json)).scalar_one())[2] == []
    assert make_factory(db).run_coordination.seat_holder(run_id=_RUN) is None


@pytest.mark.parametrize("reserved", [False, True])
def test_public_policy_reaches_local_or_recovered_staging_and_the_active_writer(db: LandscapeDB, tmp_path: Path, reserved: bool) -> None:
    policy = RunPayloadPolicy.for_storage(shared=True)
    context = staged(db, tmp_path, run_id=_RUN, policy=policy) if reserved else None
    orchestrator = Orchestrator(db)
    config, graph = _pipeline()

    class BeforeBody(Exception):
        pass

    with (
        patch.object(orchestrator, "_execute_run", side_effect=BeforeBody) as body,
        pytest.raises(BeforeBody),
    ):
        orchestrator.run(
            config,
            graph,
            payload_store=FilesystemPayloadStore(tmp_path / "payload") if context is None else context.store,
            payload_policy=policy,
            payload_context=context,
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
            shutdown_event=Event(),
        )
    active = body.call_args.kwargs["payload_store"]
    assert isinstance(active, RunPayloadStore)
    assert active.policy is policy
    assert active.authority.token == body.call_args.kwargs["coordination_token"]


def test_public_policy_conflict_refuses_before_using_a_supplied_context(db: LandscapeDB, tmp_path: Path) -> None:
    context = RunPayloadContext.stage(db, root=tmp_path / "payload", run_id=_RUN, policy=RunPayloadPolicy.for_storage(shared=True))
    config, graph = _pipeline()
    with pytest.raises(PayloadAdmissionError, match="policy"):
        Orchestrator(db).run(
            config,
            graph,
            payload_store=context.store,
            payload_context=context,
            payload_policy=RunPayloadPolicy.for_storage(shared=False),
            openrouter_catalog_sha256="b" * 64,
            openrouter_catalog_source="bundled",
        )
    with db.read_only_connection() as conn:
        assert conn.execute(select(runs_table)).first() is None
        assert not conn.execute(select(payload_uses_table)).all()


def _beating() -> list[Thread]:
    return [thread for thread in living_threads() if thread.name.startswith("run-heartbeat:")]


def _seat_end(db: LandscapeDB) -> datetime:
    with db.read_only_connection() as conn:
        end = conn.scalar(select(run_coordination_table.c.leader_heartbeat_expires_at))
    assert end is not None
    return end


def _start_with(db: LandscapeDB, root: Path, before_activation: Callable[[], None]) -> tuple[RecorderFactory, CoordinationToken]:
    """Start a run whose activation first does ``before_activation``."""
    activate = RunPayloadContext.activate

    def activation(context: RunPayloadContext, **request: Any) -> RunPayloadStore:
        before_activation()
        return activate(context, **request)

    with patch.object(RunPayloadContext, "activate", activation):
        return _initialize(db, staged(db, root, run_id=_RUN), permit=None)


def test_a_start_keeps_its_seat_while_it_takes_over_its_payloads(db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_lifecycle, "RunHeartbeatThread", partial(RunHeartbeatThread, heartbeat_seconds=0.05))
    moved = []

    def wait_for_two_beats() -> None:
        first = _seat_end(db)
        limit = monotonic() + 10
        for _ in range(2):
            while _seat_end(db) == first and monotonic() < limit:
                sleep(0.02)
            moved.append(_seat_end(db) > first)
            first = _seat_end(db)

    factory, token = _start_with(db, tmp_path, wait_for_two_beats)
    assert moved == [True, True]
    assert _beating() == []
    leader = factory.run_coordination.seat_holder(run_id=_RUN)
    assert leader is not None and leader.leader_worker_id == token.worker_id and leader.seat_live
    factory.run_coordination.release_seat(token=token)


@pytest.mark.parametrize("ending", [PayloadAdmissionError("activation refused"), KeyboardInterrupt()], ids=["error", "Ctrl-C"])
def test_an_activation_that_ends_early_leaves_no_heartbeat_and_no_seat(db: LandscapeDB, tmp_path: Path, ending: BaseException) -> None:
    during = []

    def end() -> None:
        during.extend(_beating())
        raise ending

    with pytest.raises(type(ending)):
        _start_with(db, tmp_path, end)
    assert len(during) == 1
    assert _beating() == []
    assert make_factory(db).run_coordination.seat_holder(run_id=_RUN) is None


def test_a_last_beat_that_waits_for_the_database_ends_neither_the_start_nor_the_release(db: LandscapeDB, tmp_path: Path) -> None:
    stop = RunHeartbeatThread.stop

    def too_slow(heartbeat: RunHeartbeatThread, **request: Any) -> None:
        stop(heartbeat, **request)
        raise TimeoutError("the beat still waits")

    with patch.object(RunHeartbeatThread, "stop", too_slow):
        factory, token = _start_with(db, tmp_path, lambda: None)
    factory.run_coordination.release_seat(token=token)
    # What a beat does that comes after the release.
    late = factory.run_coordination.worker_heartbeat(member_token=token.membership, window_seconds=80)
    assert isinstance(late, WorkerMembershipLost)
    assert factory.run_coordination.seat_holder(run_id=_RUN) is None


def test_activation_rechecks_authority_after_verifying_inputs(db: LandscapeDB, tmp_path: Path) -> None:
    context = staged(db, tmp_path, run_id=_RUN)
    key = context.store.store(b"initial")
    verify = RunPayloadStore.verify

    def displace(store: RunPayloadStore, keys: Any, **kwargs: Any) -> Any:
        result = verify(store, keys, **kwargs)
        assert keys == {key}
        with db.write_connection() as conn:
            conn.execute(run_coordination_table.update().values(leader_heartbeat_expires_at=datetime(2020, 1, 1, tzinfo=UTC)))
        make_factory(db).run_coordination.acquire_run_leadership(
            run_id=_RUN, worker_id="successor", window_seconds=80, entry_point="resume", payload_binding=context.store.binding
        )
        return result

    with patch.object(RunPayloadStore, "verify", displace), pytest.raises(PayloadAuthorityError):
        _initialize(db, context, permit=None)
    assert _beating() == []
    leader = make_factory(db).run_coordination.seat_holder(run_id=_RUN)
    assert leader is not None and leader.leader_worker_id == "successor"


def test_public_policy_forwarded_to_checkpoint_resume(db: LandscapeDB, tmp_path: Path) -> None:
    policy = RunPayloadPolicy.for_storage(shared=True)
    checkpoint = Checkpoint("first", _RUN, 1, datetime.now(UTC), "a" * 64, format_version=Checkpoint.CURRENT_FORMAT_VERSION)
    config, graph = _pipeline()
    orchestrator = Orchestrator(db)
    with patch.object(orchestrator._resume_coordinator, "resume") as resume:
        orchestrator.resume(
            ResumePoint(checkpoint, 1),
            config,
            graph,
            payload_store=FilesystemPayloadStore(tmp_path / "payload"),
            payload_policy=policy,
        )
    assert resume.call_args.kwargs["payload_policy"] is policy
