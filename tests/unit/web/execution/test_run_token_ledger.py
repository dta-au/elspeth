"""Task I1 run adapter: a run's Landscape LLM calls become token-ledger entries on every terminal path."""

from __future__ import annotations

import ast
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest
from sqlalchemy import event

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import calls_table
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease, SessionStoreWaitEnded
from elspeth.web.coordination.quota_authority import TokenUsageEntry
from elspeth.web.execution import service as execution_service
from elspeth.web.execution.service import ExecutionServiceImpl, _run_token_usage_entries
from elspeth.web.sessions.service import SessionServiceImpl
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db

T0 = datetime(2026, 9, 13, 23, 59, 58, tzinfo=UTC)


def test_run_entries_are_the_llm_calls_in_creation_order_with_their_node_model() -> None:
    """Completion audit timestamps retain their actual UTC day across midnight."""
    db = make_landscape_db()
    factory = make_factory(db)
    schema = SchemaConfig.from_dict({"mode": "observed"})
    run_id = "run-token-ledger"
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    coordination = leader_coordination_token(factory, run_id)
    source = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="inline_blob",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        schema_config=schema,
    )
    openai = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="llm",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={"model": "openai/run-model"},
        schema_config=schema,
    )
    azure = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="azure_llm",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={"model": None, "deployment_name": "azure-deployment"},
        schema_config=schema,
    )
    _row, token = factory.data_flow.create_row_with_token(
        coordination_token=coordination,
        source_node_id=source.node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"text": "x"},
    )
    openai_state = factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=openai.node_id,
        coordination_token=coordination,
        step_index=1,
        input_data={"text": "x"},
        output_data={"label": 1},
        duration_ms=1.0,
    )
    azure_state = factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=azure.node_id,
        coordination_token=coordination,
        step_index=2,
        input_data={"text": "x"},
        output_data={"label": 2},
        duration_ms=1.0,
    )
    operation = factory.execution.begin_operation(coordination_token=coordination, node_id=source.node_id, operation_type="source_load")

    def insert_call(
        call_id: str,
        *,
        offset: int,
        call_type: CallType = CallType.LLM,
        status: CallStatus = CallStatus.SUCCESS,
        state_id: str | None = None,
        operation_id: str | None = None,
        prompt: int | None = None,
        completion: int | None = None,
    ) -> None:
        with db.write_connection() as conn:
            conn.execute(
                calls_table.insert().values(
                    effect_class="paid",
                    settled_at=T0 + timedelta(seconds=offset),
                    call_id=call_id,
                    state_id=state_id,
                    operation_id=operation_id,
                    call_index=offset,
                    call_type=call_type.value,
                    status=status.value,
                    request_hash=fake_sha256(f"{call_id}-request"),
                    created_at=T0 + timedelta(seconds=offset),
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                )
            )

    insert_call("c5-azure-reported-error", offset=5, status=CallStatus.ERROR, state_id=azure_state.state_id, prompt=3, completion=0)
    insert_call("c1-openai", offset=1, state_id=openai_state.state_id, prompt=10, completion=5)
    insert_call("c2-transport", offset=2, call_type=CallType.HTTP, state_id=openai_state.state_id, prompt=99, completion=99)
    insert_call("c3-openai-unreported-error", offset=3, status=CallStatus.ERROR, state_id=openai_state.state_id)
    insert_call("c4-operation-unreported", offset=4, operation_id=operation.operation_id)

    assert _run_token_usage_entries(db, landscape_run_id=run_id) == (
        TokenUsageEntry(
            model="openai/run-model",
            prompt_tokens=10,
            completion_tokens=5,
            cached_prompt_tokens=None,
            reasoning_tokens=None,
            call_id="c1-openai",
            recorded_at=T0 + timedelta(seconds=1),
        ),
        TokenUsageEntry(
            model="openai/run-model",
            prompt_tokens=None,
            completion_tokens=None,
            cached_prompt_tokens=None,
            reasoning_tokens=None,
            call_id="c3-openai-unreported-error",
            recorded_at=T0 + timedelta(seconds=3),
        ),
        TokenUsageEntry(
            model="inline_blob",
            prompt_tokens=None,
            completion_tokens=None,
            cached_prompt_tokens=None,
            reasoning_tokens=None,
            call_id="c4-operation-unreported",
            recorded_at=T0 + timedelta(seconds=4),
        ),
        TokenUsageEntry(
            model="azure-deployment",
            prompt_tokens=3,
            completion_tokens=0,
            cached_prompt_tokens=None,
            reasoning_tokens=None,
            call_id="c5-azure-reported-error",
            recorded_at=T0 + timedelta(seconds=5),
        ),
    )


def test_every_terminal_run_path_charges_the_run_token_ledger() -> None:
    """Result, graceful shutdown and exception recovery each charge the run's calls (sso-design.md:1371)."""
    tree = ast.parse(Path(execution_service.__file__).read_text(encoding="utf-8"))
    impl = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ExecutionServiceImpl")
    methods = {node.name: node for node in impl.body if isinstance(node, ast.FunctionDef)}

    def charges(name: str) -> int:
        return sum(
            1
            for node in ast.walk(methods[name])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_record_run_token_usage"
        )

    # The extra pipeline call reconciles a resumed worker before new dispatch.
    assert (charges("_run_pipeline"), charges("_persist_failed_run_status")) == (3, 1)


@pytest.mark.parametrize("ended", [SessionStoreWaitEnded(), SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)])
def test_a_charge_that_is_not_stored_does_not_replace_the_failure_that_is_being_recorded(ended: Exception) -> None:
    """The run is stored as failed by then. Its last event must still follow, and the next pass charges its calls."""
    service = Mock(spec=ExecutionServiceImpl, _session_service=Mock(spec=SessionServiceImpl))
    service._call_async.side_effect = lambda call: call.close()
    service._record_run_token_usage.side_effect = ended
    reported = ExecutionServiceImpl._persist_failed_run_status(
        service, uuid4(), error="the node failed", session_operation_lease=Mock(spec=SessionOperationLease), landscape_db=None
    )
    assert reported == type(ended).__name__
    service._session_service.update_run_status.assert_called_once()


def _call_owner(db: LandscapeDB, run_id: str, parent: str) -> dict[str, str]:
    """Begin a run that has one node state or one operation; return the column that names it as a call's parent."""
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    coordination = leader_coordination_token(factory, run_id)
    schema = SchemaConfig.from_dict({"mode": "observed"})
    source = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="llm",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={"model": "openai/run-model"},
        schema_config=schema,
    )
    if parent == "operation":
        operation = factory.execution.begin_operation(coordination_token=coordination, node_id=source.node_id, operation_type="source_load")
        return {"operation_id": operation.operation_id}
    _row, token = factory.data_flow.create_row_with_token(
        coordination_token=coordination,
        source_node_id=source.node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"text": "x"},
    )
    transform = factory.data_flow.register_node(
        coordination_token=coordination,
        plugin_name="llm",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={"model": "openai/run-model"},
        schema_config=schema,
    )
    state = factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=transform.node_id,
        coordination_token=coordination,
        step_index=1,
        input_data={"text": "x"},
        output_data={"label": 1},
        duration_ms=1.0,
    )
    return {"state_id": state.state_id}


def _answered_lease() -> Mock:
    """The run's lease while the session store answers: it makes each statement once."""
    lease: Mock = create_autospec(SessionOperationLease, instance=True)
    lease.until_answered.side_effect = lambda statement: statement()
    return lease


@pytest.mark.parametrize("parent", ["node state", "operation"])
def test_settling_one_call_reads_that_call_and_not_the_earlier_ones(parent: str) -> None:
    """The database's own work for one settlement is the same after 5 and after 500 earlier calls.

    SQLite reports every step of its statements to the progress handler, so a
    scan that returns one row is counted like a scan that returns them all.
    """
    steps: dict[int, int] = {}
    for earlier in (5, 500):
        db = make_landscape_db()
        run_id = "run-one-settlement"
        owner = _call_owner(db, run_id, parent)
        with db.write_connection() as conn:
            conn.execute(
                calls_table.insert(),
                [
                    {
                        "call_id": f"call-{index}",
                        **owner,
                        "call_index": index,
                        "call_type": CallType.LLM.value,
                        "status": CallStatus.SUCCESS.value,
                        "request_hash": fake_sha256(f"call-{index}-request"),
                        "created_at": T0 + timedelta(seconds=index),
                        "settled_at": T0 + timedelta(seconds=index),
                        "effect_class": "paid",
                        "prompt_tokens": index,
                        "completion_tokens": 1,
                    }
                    for index in range(earlier + 1)
                ],
            )
        sessions = create_autospec(SessionServiceImpl, instance=True)
        service = create_autospec(ExecutionServiceImpl, instance=True)
        service._session_service = sessions
        counted: list[None] = []

        def _count_steps(_conn: object, cursor: sqlite3.Cursor, *_rest: object, counted: list[None] = counted) -> None:
            cursor.connection.set_progress_handler(lambda: counted.append(None), 1)

        event.listen(db.engine, "before_cursor_execute", _count_steps)
        ExecutionServiceImpl._settle_run_llm_call(
            service,
            uuid4(),
            _answered_lease(),
            "the-attempt",
            f"call-{earlier}",
            landscape_db=db,
            landscape_run_id=run_id,
        )
        steps[earlier] = len(counted)
        entry = sessions.settle_run_provider_attempt_sync.call_args.kwargs["entry"]
        assert (entry.call_id, entry.prompt_tokens) == (f"call-{earlier}", earlier)
    assert steps[5] > 0
    assert steps[500] <= steps[5] * 1.2, steps


def test_settling_a_call_that_the_run_did_not_record_is_refused() -> None:
    """The refusal of an outcome without its durable call is unchanged by the narrow read."""
    db = make_landscape_db()
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-without-calls")
    sessions = create_autospec(SessionServiceImpl, instance=True)
    service = create_autospec(ExecutionServiceImpl, instance=True)
    service._session_service = sessions
    with pytest.raises(AuditIntegrityError, match="exactly one durable LLM call"):
        ExecutionServiceImpl._settle_run_llm_call(
            service,
            uuid4(),
            _answered_lease(),
            "the-attempt",
            "no-such-call",
            landscape_db=db,
            landscape_run_id="run-without-calls",
        )
    sessions.settle_run_provider_attempt_sync.assert_not_called()


@pytest.mark.parametrize("parent", ["node state", "operation"])
def test_settling_a_call_of_another_run_is_refused(parent: str) -> None:
    db = make_landscape_db()
    _call_owner(db, "this-run", parent)
    owner = _call_owner(db, "the-other-run", parent)
    with db.write_connection() as conn:
        conn.execute(
            calls_table.insert().values(
                effect_class="paid",
                settled_at=T0,
                call_id="call-of-the-other-run",
                **owner,
                call_index=0,
                call_type=CallType.LLM.value,
                status=CallStatus.SUCCESS.value,
                request_hash=fake_sha256("request"),
                created_at=T0,
                prompt_tokens=1,
                completion_tokens=1,
            )
        )
    sessions = create_autospec(SessionServiceImpl, instance=True)
    service = create_autospec(ExecutionServiceImpl, instance=True)
    service._session_service = sessions
    with pytest.raises(AuditIntegrityError, match="exactly one durable LLM call"):
        ExecutionServiceImpl._settle_run_llm_call(
            service,
            uuid4(),
            _answered_lease(),
            "the-attempt",
            "call-of-the-other-run",
            landscape_db=db,
            landscape_run_id="this-run",
        )
    sessions.settle_run_provider_attempt_sync.assert_not_called()
