"""Concurrency proofs for atomic composer transform splices."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine
from tests.helpers.composer_operations import SettledComposerOperation, message_body, running_operation_async, submit_and_settle
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.timeline import Timeline
from tests.integration.web.conftest import _ensure_released_session_operation_fence, _make_session
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness
from tests.unit.web.sessions.test_routes import _make_app

from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory
from elspeth.web.composer.context_budget_history import ContextBudgetHistory
from elspeth.web.composer.graph_recovery import GraphRecoveryContext
from elspeth.web.composer.protocol import ComposerResult, RetainedOperationContext
from elspeth.web.composer.provider_quota import ProviderInvocationOwner
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import execute_tool
from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.required_work import RequiredWorkBinding
from elspeth.web.sessions._persist_payload import RedactedToolRow, StatePayload
from elspeth.web.sessions.composer_async_worker import ComposerAsyncWorker
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl, StaleComposeStateError
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer


def _node(node_id: str, *, input_name: str, output_name: str) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin="passthrough",
        input=input_name,
        on_success=output_name,
        on_error="discard",
        options={"schema": {"mode": "observed"}},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _initial_state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "rows.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            _node("before", input_name="rows", output_name="middle"),
            _node("after", input_name="middle", output_name="result"),
        ),
        edges=(
            EdgeSpec(id="source-before", from_node="source", to_node="before", edge_type="on_success", label=None),
            EdgeSpec(id="before-after", from_node="before", to_node="after", edge_type="on_success", label=None),
            EdgeSpec(id="after-output", from_node="after", to_node="result", edge_type="on_success", label=None),
        ),
        outputs=(
            OutputSpec(
                name="result",
                plugin="json",
                options={
                    "path": "out.jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="splice concurrency"),
        version=1,
    )


def _splice_arguments() -> dict[str, object]:
    return {
        "predecessor_id": "before",
        "successor_id": "after",
        "node": {
            "id": "inserted",
            "plugin": "passthrough",
            "options": {"schema": {"mode": "observed"}},
            "on_error": "discard",
        },
    }


def _policy_context() -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return PolicyCatalogView.for_trained_operator(catalog, snapshot), snapshot


def _state_data(state: CompositionState) -> CompositionStateData:
    payload = state.to_dict()
    return CompositionStateData(
        sources=payload["sources"],
        nodes=payload["nodes"],
        edges=payload["edges"],
        outputs=payload["outputs"],
        metadata_=payload["metadata"],
        is_valid=state.validate().is_valid,
    )


async def _save_seed_state(
    service: SessionServiceImpl,
    session_id: uuid.UUID,
    state: CompositionStateData,
) -> CompositionStateRecord:
    """Persist a test seed under a short-lived real COMPOSE lease."""
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        return await service.save_composition_state(
            session_id,
            state,
            provenance="session_seed",
            session_operation_context=context,
        )
    finally:
        await service._run_sync(service.session_operation_authority.release, context)


class _BlockingSpliceComposer:
    """Execute the real splice handler while exposing route-lock ordering."""

    def __init__(self, timeline: Timeline) -> None:
        self._timeline = timeline
        self._catalog, self._snapshot = _policy_context()
        self.input_versions: list[int] = []
        self.already_applied: list[bool] = []
        self.first_call_started = asyncio.Event()
        self.second_call_started = asyncio.Event()
        self.release_first_call = asyncio.Event()

    async def compose(
        self,
        message: str,
        chat_messages: list[dict[str, object]],
        state: CompositionState,
        *,
        session_id: str | None = None,
        current_state_id: str | None = None,
        user_id: str | None = None,
        progress: Any = None,
        user_message_id: str | None = None,
        session_operation_context: SessionOperationContext | None = None,
        completion_gates: Any = None,
        budget_seconds: float | None = None,
        required_work: RequiredWorkBinding | None = None,
        provider_owner: ProviderInvocationOwner | None = None,
        recovery_context: GraphRecoveryContext | None = None,
        retained_operation_context: RetainedOperationContext | None = None,
        advisor_history: AdvisorTranscriptHistory | None = None,
        context_budget_history: ContextBudgetHistory | None = None,
    ) -> ComposerResult:
        del (
            message,
            chat_messages,
            session_id,
            current_state_id,
            user_id,
            progress,
            user_message_id,
            session_operation_context,
            completion_gates,
            budget_seconds,
            required_work,
            provider_owner,
            recovery_context,
            retained_operation_context,
            advisor_history,
            context_budget_history,
        )
        call = len(self.input_versions) + 1
        self._timeline.mark(f"compose call {call} entered")
        result = execute_tool(
            "splice_transform",
            _splice_arguments(),
            state,
            self._catalog,
            plugin_snapshot=self._snapshot,
        )
        self._timeline.mark(f"compose call {call}: splice executed")
        assert result.success, result.data
        self.input_versions.append(state.version)
        replayed = bool(result.data["already_applied"])
        self.already_applied.append(replayed)
        if len(self.input_versions) == 1:
            self.first_call_started.set()
            self._timeline.mark("compose call 1: first_call_started set")
            await self.release_first_call.wait()
        else:
            self.second_call_started.set()
        return ComposerResult(
            message=f"already_applied={str(replayed).lower()}",
            state=result.updated_state,
        )


def _record_operation_path(
    timeline: Timeline, worker: ComposerAsyncWorker, service: SessionServiceImpl, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mark the inline driver's steps, each worker-pool call where it runs, and the turn's session reads and writes.

    A pool call's "running in the worker pool" mark comes from the pool thread. The gap before it holds
    event-loop scheduling, pool admission and queueing together; SQL and SQLite lock waits sit inside
    its span. Session-lock contention is not timed directly: while the lock is held elsewhere, the
    queued-outcome check repeats every 0.25 s before the durable start runs. A session-service mark spans
    the whole async call (its pool work, SQL and projection) and is made on the event loop.
    """

    def timed(label: str, method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def run(*args: Any, **kwargs: Any) -> Any:
            timeline.mark(f"{label} entered")
            try:
                result = await method(*args, **kwargs)
            except BaseException as error:
                timeline.mark(f"{label} raised {type(error).__name__}")
                raise
            timeline.mark(f"{label} returned")
            return result

        return run

    def pooled(label: str, method: Callable[..., Any]) -> Callable[..., Any]:
        def run(*args: Any, **kwargs: Any) -> Any:
            timeline.mark(f"{label} running in the worker pool")
            try:
                result = method(*args, **kwargs)
            except BaseException as error:
                timeline.mark(f"{label} raised {type(error).__name__}")
                raise
            timeline.mark(f"{label} finished")
            return result

        return run

    authority = worker._authority
    operations = service.session_operation_authority
    monkeypatch.setattr(worker, "reap_once", timed("reaper pass", worker.reap_once))
    monkeypatch.setattr(worker, "_claim_once", timed("claim pass", worker._claim_once))
    monkeypatch.setattr(worker, "_job", timed("operation job", worker._job))
    monkeypatch.setattr(worker, "_queued_outcome", timed("queued-outcome check", worker._queued_outcome))
    monkeypatch.setattr(worker, "_run_started", timed("operation running under its lease", worker._run_started))
    monkeypatch.setattr(authority, "list_expired_queued", pooled("list_expired_queued", authority.list_expired_queued))
    monkeypatch.setattr(authority, "list_expired_running", pooled("list_expired_running", authority.list_expired_running))
    monkeypatch.setattr(authority, "claim_next", pooled("claim_next", authority.claim_next))
    monkeypatch.setattr(authority, "get_for_turn", pooled("get_for_turn", authority.get_for_turn))
    monkeypatch.setattr(authority, "get_with_database_now", pooled("get_with_database_now", authority.get_with_database_now))
    monkeypatch.setattr(authority, "renew_claim", pooled("renew_claim", authority.renew_claim))
    monkeypatch.setattr(
        authority, "list_failure_outcomes", pooled("retained history list_failure_outcomes", authority.list_failure_outcomes)
    )
    monkeypatch.setattr(SessionOperationLease, "adopt", staticmethod(timed("lease adoption", SessionOperationLease.adopt)))
    monkeypatch.setattr(
        operations,
        "start_composer_async_operation",
        pooled("durable start", operations.start_composer_async_operation),
    )
    monkeypatch.setattr(service, "get_session", timed("session read get_session", service.get_session))
    monkeypatch.setattr(
        service,
        "load_graph_recovery_context",
        timed("session read load_graph_recovery_context", service.load_graph_recovery_context),
    )
    monkeypatch.setattr(
        service,
        "add_message_with_transcript",
        timed("session write add_message_with_transcript", service.add_message_with_transcript),
    )
    monkeypatch.setattr(service, "get_messages", timed("session read get_messages", service.get_messages))
    monkeypatch.setattr(
        service,
        "list_composition_proposals",
        timed("session read list_composition_proposals", service.list_composition_proposals),
    )


@pytest.mark.asyncio
async def test_concurrent_http_splices_serialize_reload_and_apply_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timeline = Timeline()
    app, service = _make_app(tmp_path)
    composer = _BlockingSpliceComposer(timeline)
    app.state.composer_service = composer
    _record_operation_path(timeline, app.state.composer_async_worker, service, monkeypatch)

    async with timeline.capture(), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/sessions", json={"title": "Splice concurrency proof"})
        assert created.status_code == 201
        session_id = uuid.UUID(created.json()["id"])
        initial_record = await _save_seed_state(service, session_id, _state_data(_initial_state()))
        path = f"/api/sessions/{session_id}/messages"
        first_body = message_body("Insert the transform", state_id=initial_record.id)
        async with running_operation_async(client, app, path=path, body=first_body) as operation:
            timeline.mark("first message accepted (202); inline driver task created")
            try:
                timeline.mark("2 s wait for the first compose call started")
                try:
                    await asyncio.wait_for(composer.first_call_started.wait(), timeout=2.0)
                except TimeoutError:
                    timeline.mark("2 s wait for the first compose call timed out")
                    raise
                timeline.mark("2 s wait for the first compose call ended: started")
                refused = await client.post(path, json=message_body("Insert the same transform", state_id=initial_record.id))
                assert refused.status_code == 409, refused.text
                assert refused.json()["detail"]["error_type"] == "composer_operation_active"
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(composer.second_call_started.wait(), timeout=0.3)
                assert composer.input_versions == [initial_record.version]
                assert composer.already_applied == [False]
            finally:
                composer.release_first_call.set()
            await operation.drive
            terminal = await client.get(operation.poll_path)
            assert terminal.status_code == 200, terminal.text
            assert terminal.json()["operation_id"] == first_body["operation_id"]
            assert terminal.json()["status"] == "completed", terminal.text
            first_settled = SettledComposerOperation(operation.accepted, terminal)
        head = await service.get_current_state(session_id)
        assert head is not None
        second_settled = await submit_and_settle(
            client,
            app,
            path=path,
            body=message_body("Insert the same transform", state_id=head.id),
        )
        assert second_settled.final.json()["status"] == "completed", second_settled.final.text
        # Read the actual immutable result mappings after authoritative terminal GET.
        first_result = first_settled.result()
        second_result = second_settled.result()

    assert first_settled.accepted.status_code == 202, first_settled.accepted.text
    assert second_settled.accepted.status_code == 202, second_settled.accepted.text
    assert first_settled.final.status_code == 200, first_settled.final.text
    assert second_settled.final.status_code == 200, second_settled.final.text
    assert composer.input_versions == [initial_record.version, initial_record.version + 1]
    assert composer.already_applied == [False, True]
    assert first_result["message"]["content"] == "already_applied=false"
    assert second_result["message"]["content"] == "already_applied=true"
    assert first_result["state"]["version"] == initial_record.version + 1
    assert second_result["state"] is None

    current = await service.get_current_state(session_id)
    versions = await service.get_state_versions(session_id)
    assert current is not None
    assert current.version == initial_record.version + 1
    assert len(versions) == 2
    assert [node.id for node in state_from_record(current).nodes] == ["before", "inserted", "after"]


@pytest.fixture(scope="module")
def postgres_engine() -> Iterator[Engine]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        engine = create_session_engine(postgres_url)
        initialize_session_schema(engine)
        try:
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def postgres_service(postgres_engine: Engine, tmp_path: Path) -> SessionServiceImpl:
    return FencedSessionServiceHarness(
        postgres_engine,
        data_dir=tmp_path,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.composer.splice.concurrency"),
    )


def test_concurrent_postgres_splice_persistence_rejects_stale_writer_without_lost_update(
    postgres_service: SessionServiceImpl,
) -> None:
    session_id = uuid.uuid4()
    with postgres_service._engine.begin() as connection:
        _make_session(
            connection,
            session_id=str(session_id),
            title="PostgreSQL splice concurrency proof",
        )
    _ensure_released_session_operation_fence(postgres_service, session_id)

    initial_state = _initial_state()
    initial_record = asyncio.run(
        _save_seed_state(
            postgres_service,
            session_id,
            _state_data(initial_state),
        )
    )
    catalog, snapshot = _policy_context()
    splice = execute_tool(
        "splice_transform",
        _splice_arguments(),
        initial_state,
        catalog,
        plugin_snapshot=snapshot,
    )
    assert splice.success, splice.data
    winning_data = _state_data(splice.updated_state)

    barrier = threading.Barrier(2)
    successes: list[str | None] = []
    stale_rejections: list[StaleComposeStateError] = []
    unexpected: list[BaseException] = []
    compose_context = postgres_service.session_operation_authority.acquire(
        session_id=session_id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=postgres_service.session_operation_owner_instance_id,
        lease_seconds=postgres_service.session_operation_lease_seconds,
    )

    def persist(writer: str) -> None:
        tool_call_id = f"splice-{writer}"
        try:
            barrier.wait(timeout=10)
            outcome = postgres_service.persist_compose_turn(
                session_id=str(session_id),
                assistant_content="Splice complete.",
                redacted_assistant_tool_calls=({"id": tool_call_id, "function": {"name": "splice_transform"}},),
                redacted_tool_rows=(
                    RedactedToolRow(
                        tool_call_id,
                        '{"success":true}',
                        StatePayload(
                            data=winning_data,
                            derived_from_state_id=str(initial_record.id),
                        ),
                    ),
                ),
                parent_composition_state_id=str(initial_record.id),
                expected_current_state_id=str(initial_record.id),
                writer_principal="compose_loop",
                plugin_crash_pending=False,
                session_operation_context=compose_context,
            )
            successes.append(outcome.current_state_id)
        except StaleComposeStateError as exc:
            stale_rejections.append(exc)
        except BaseException as exc:  # pragma: no cover - failure diagnostics
            unexpected.append(exc)

    workers = [
        threading.Thread(target=persist, args=("a",), name="splice-writer-a"),
        threading.Thread(target=persist, args=("b",), name="splice-writer-b"),
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
    finally:
        postgres_service.session_operation_authority.release(compose_context)

    assert all(not worker.is_alive() for worker in workers)
    assert unexpected == []
    assert len(successes) == 1
    assert len(stale_rejections) == 1

    current = asyncio.run(postgres_service.get_current_state(session_id))
    versions = asyncio.run(postgres_service.get_state_versions(session_id))
    assert current is not None
    assert current.id == uuid.UUID(successes[0])
    assert current.version == initial_record.version + 1
    assert len(versions) == 2
    assert state_from_record(current).to_dict() == splice.updated_state.to_dict()
