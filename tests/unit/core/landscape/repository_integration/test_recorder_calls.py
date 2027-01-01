# tests/unit/core/landscape/repository_integration/test_recorder_calls.py
"""Tests for external call recording API.

Tests ExecutionRepository.record_call() and QueryRepository.get_calls() methods.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, Update, event, select
from sqlalchemy.exc import IntegrityError
from tests.fixtures.landscape import claim_test_work_item, leader_coordination_token, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import owner_uses

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.row_data import CallDataState
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.core.landscape.schema import calls_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore


def _state_member(factory: RecorderFactory, state_id: str) -> WorkerMembershipToken:
    state = factory.execution.get_node_state(state_id)
    assert state is not None
    token = factory.query.get_token(state.token_id)
    assert token is not None
    return leader_coordination_token(factory, token.run_id).membership


def _state_claim(factory: RecorderFactory, state_id: str) -> TokenWorkItem:
    state = factory.execution.get_node_state(state_id)
    assert state is not None
    return claim_test_work_item(
        factory,
        member_token=_state_member(factory, state_id),
        token_id=state.token_id,
        node_id=state.node_id,
        step_index=state.step_index,
    )


@dataclass(frozen=True, slots=True)
class _ManagedCall:
    factory: RecorderFactory
    store: RunPayloadStore
    state_id: str
    claim: TokenWorkItem
    member: WorkerMembershipToken


@pytest.fixture
def managed_call(tmp_path: Path) -> Iterator[_ManagedCall]:
    """Admit a run, publish its input row and claim the transform that owns the call."""
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("transform", node_type=NodeType.TRANSFORM, plugin_name="llm_transform")
    graph.add_edge("source", "transform", label="continue")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        store = active_run_payload(db, tmp_path / "payloads", "run", dependencies=PayloadDependencyPlan.from_graph(graph))
        factory = RecorderFactory(db, payload_store=store)
        leader = leader_coordination_token(factory, store.run_id)
        register_test_node(factory.data_flow, store.run_id, "source", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, store.run_id, "transform", plugin_name="llm_transform")
        data = {"input": "test"}
        row, token = factory.data_flow.create_row_with_token(
            "source", 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
        claim = factory.scheduler.enqueue_ready_claimed(
            member_token=leader.membership,
            token_id=token.token_id,
            row_id=row.row_id,
            node_id="transform",
            step_index=0,
            ingest_sequence=0,
            row_payload_json=serialize_row_payload(PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))),
            lease_owner=leader.worker_id,
            lease_seconds=300,
        )
        state = factory.execution.begin_node_state(token.token_id, "transform", 0, data, member_token=leader.membership)
        yield _ManagedCall(factory, store, state.state_id, claim, leader.membership)


class TestRecordCall:
    """Tests for ExecutionRepository.record_call()."""

    @pytest.fixture
    def landscape_factory(self) -> RecorderFactory:
        """Create factory with in-memory DB."""
        db = LandscapeDB.in_memory()
        return RecorderFactory(db)

    @pytest.fixture
    def state_id(self, landscape_factory: RecorderFactory) -> str:
        """Create a node state to attach calls to."""
        schema = SchemaConfig.from_dict({"mode": "observed"})
        run = landscape_factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = landscape_factory.data_flow.register_node(
            coordination_token=leader_coordination_token(landscape_factory, run.run_id),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=schema,
        )
        _, token = landscape_factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(landscape_factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"input": "test"},
            source_row_index=0,
            ingest_sequence=0,
        )
        state = landscape_factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=node.node_id,
            member_token=leader_coordination_token(landscape_factory, run.run_id).membership,
            step_index=0,
            input_data={"input": "test"},
        )
        return state.state_id

    def test_record_successful_llm_call(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording a successful LLM call."""
        call = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"model": "gpt-4", "prompt": "Hello"}),
            response_data=RawCallPayload({"completion": "Hi there!"}),
            latency_ms=150.5,
        )

        assert call.call_id is not None
        assert call.state_id == state_id
        assert call.call_index == 0
        assert call.call_type == CallType.LLM
        assert call.status == CallStatus.SUCCESS
        assert call.request_hash is not None
        assert call.response_hash is not None
        assert call.latency_ms == 150.5
        assert call.error_json is None

    def test_record_failed_call_with_error(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording a failed call with error details."""
        call = landscape_factory.execution.record_call(
            effect_class=CallEffect.READS,
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.ERROR,
            request_data=RawCallPayload({"url": "https://api.example.com"}),
            error=RawCallPayload({"code": 500, "message": "Internal Server Error"}),
            latency_ms=50.0,
        )

        assert call.status == CallStatus.ERROR
        assert call.response_hash is None
        assert call.error_json is not None
        assert "500" in call.error_json

    def test_multiple_calls_same_state(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording multiple calls for the same state."""
        call1 = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "First"}),
            response_data=RawCallPayload({"response": "First response"}),
        )
        call2 = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=1,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Second"}),
            response_data=RawCallPayload({"response": "Second response"}),
        )

        assert call1.call_index == 0
        assert call2.call_index == 1

        # Verify via get_calls
        calls = landscape_factory.query.get_calls(state_id)
        assert len(calls) == 2
        assert calls[0].call_index == 0
        assert calls[1].call_index == 1

    def test_persisted_call_fields_match_expected_values(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Verify all persisted call fields match expected values.

        P1 audit trail verification: Tests must not just check non-null,
        but verify actual values match expected hashes and enums.
        """
        from elspeth.core.canonical import stable_hash

        request_data = {"model": "gpt-4", "prompt": "Hello"}
        response_data = {"completion": "Hi there!"}

        landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload(response_data),
            latency_ms=150.5,
        )

        # Retrieve persisted call via get_calls
        calls = landscape_factory.query.get_calls(state_id)
        persisted = calls[0]

        # Verify enums are actual enum types (not strings)
        assert isinstance(persisted.call_type, CallType), f"call_type should be CallType enum, got {type(persisted.call_type)}"
        assert isinstance(persisted.status, CallStatus), f"status should be CallStatus enum, got {type(persisted.status)}"
        assert persisted.call_type == CallType.LLM
        assert persisted.status == CallStatus.SUCCESS

        # Verify hashes match expected stable_hash values
        expected_request_hash = stable_hash(request_data)
        expected_response_hash = stable_hash(response_data)
        assert persisted.request_hash == expected_request_hash, (
            f"request_hash mismatch: expected {expected_request_hash}, got {persisted.request_hash}"
        )
        assert persisted.response_hash == expected_response_hash, (
            f"response_hash mismatch: expected {expected_response_hash}, got {persisted.response_hash}"
        )

        # Verify other fields
        assert persisted.call_index == 0
        assert persisted.latency_ms == 150.5
        assert persisted.error_json is None

    def test_persisted_error_call_fields(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Verify error call fields are correctly persisted."""
        from elspeth.core.canonical import canonical_json, stable_hash

        request_data = {"url": "https://api.example.com"}
        error_data = {"code": 500, "message": "Internal Server Error"}

        landscape_factory.execution.record_call(
            effect_class=CallEffect.READS,
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.ERROR,
            request_data=RawCallPayload(request_data),
            error=RawCallPayload(error_data),
            latency_ms=50.0,
        )

        # Retrieve persisted call
        calls = landscape_factory.query.get_calls(state_id)
        persisted = calls[0]

        # Verify enum types and values
        assert isinstance(persisted.call_type, CallType)
        assert isinstance(persisted.status, CallStatus)
        assert persisted.call_type == CallType.HTTP
        assert persisted.status == CallStatus.ERROR

        # Verify request hash
        expected_request_hash = stable_hash(request_data)
        assert persisted.request_hash == expected_request_hash

        # Verify error_json matches canonical serialization
        expected_error_json = canonical_json(error_data)
        assert persisted.error_json == expected_error_json

        # Verify no response hash for error calls
        assert persisted.response_hash is None

    def test_call_with_payload_refs(self, managed_call: _ManagedCall) -> None:
        """Both explicit refs are published and readable under their own call roles."""
        request = {"prompt": "Large prompt..."}
        response = {"response": "Large response..."}
        request_ref = managed_call.store.store(canonical_json(request).encode("utf-8"))
        response_ref = managed_call.store.store(canonical_json(response).encode("utf-8"))
        execution = managed_call.factory.execution
        call = execution.record_call(
            state_id=managed_call.state_id,
            member_token=managed_call.member,
            work_item=managed_call.claim,
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload(request),
            response_data=RawCallPayload(response),
            request_ref=request_ref,
            response_ref=response_ref,
        )

        assert call.request_ref == request_ref
        assert call.response_ref == response_ref
        assert execution.get_call_request_data(call.call_id).data == request
        assert execution.get_call_response_data(call.call_id).data == response

    def test_duplicate_call_index_rejected_at_db_level(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test that duplicate (state_id, call_index) is rejected at DB level.

        The schema has a partial unique index: UNIQUE(state_id, call_index) WHERE state_id IS NOT NULL.
        This enforces call ordering uniqueness for audit integrity - call_index must be
        unambiguous for replay/verification.

        Callers should use allocate_call_index() to get unique indices, but the DB
        constraint serves as defense-in-depth against bugs that might bypass the allocator.
        """
        from elspeth.core.landscape.errors import LandscapeRecordError

        # First call succeeds
        landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "First"}),
            response_data=RawCallPayload({"response": "First"}),
        )

        # Duplicate call_index is rejected by DB constraint
        with pytest.raises(LandscapeRecordError) as exc_info:
            landscape_factory.execution.record_call(
                state_id=state_id,
                member_token=_state_member(landscape_factory, state_id),
                work_item=_state_claim(landscape_factory, state_id),
                call_index=0,  # Same index - rejected at DB level
                call_type=CallType.LLM,
                status=CallStatus.SUCCESS,
                request_data=RawCallPayload({"prompt": "Second"}),
                response_data=RawCallPayload({"response": "Second"}),
            )
        assert isinstance(exc_info.value.__cause__, IntegrityError)

    def test_invalid_state_id_raises_integrity_error(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """A valid claim cannot authorize a call against a missing state."""
        member = _state_member(landscape_factory, state_id)
        claim = _state_claim(landscape_factory, state_id)
        with pytest.raises(AuditIntegrityError, match="state"):
            landscape_factory.execution.record_call(
                state_id="nonexistent_state_id",
                member_token=member,
                work_item=claim,
                call_index=0,
                call_type=CallType.LLM,
                status=CallStatus.SUCCESS,
                request_data=RawCallPayload({"prompt": "Test"}),
                response_data=RawCallPayload({"response": "Test"}),
            )

    def test_record_http_call(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording an HTTP call type."""
        call = landscape_factory.execution.record_call(
            effect_class=CallEffect.READS,
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"method": "GET", "url": "https://api.example.com/data"}),
            response_data=RawCallPayload({"status": 200, "body": {"data": "result"}}),
            latency_ms=250.0,
        )

        assert call.call_type == CallType.HTTP
        assert call.latency_ms == 250.0

    def test_record_sql_call(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording a SQL call type."""
        call = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.SQL,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"query": "SELECT * FROM users WHERE id = ?", "params": [42]}),
            response_data=RawCallPayload({"rows": [{"id": 42, "name": "Alice"}]}),
            latency_ms=15.0,
        )

        assert call.call_type == CallType.SQL

    def test_record_filesystem_call(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording a filesystem call type."""
        call = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.FILESYSTEM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"operation": "read", "path": "/data/config.json"}),
            response_data=RawCallPayload({"content": '{"key": "value"}'}),
            latency_ms=5.0,
        )

        assert call.call_type == CallType.FILESYSTEM

    def test_call_without_latency(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording a call without latency information."""
        call = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Test"}),
            response_data=RawCallPayload({"response": "Test response"}),
            # No latency_ms provided
        )

        assert call.latency_ms is None

    def test_error_call_without_response(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test recording an error call with no response data."""
        call = landscape_factory.execution.record_call(
            effect_class=CallEffect.READS,
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.ERROR,
            request_data=RawCallPayload({"url": "https://api.example.com/timeout"}),
            # No response_data - the call timed out
            error=RawCallPayload({"type": "timeout", "message": "Request timed out after 30s"}),
            latency_ms=30000.0,
        )

        assert call.status == CallStatus.ERROR
        assert call.response_hash is None
        assert call.error_json is not None
        assert "timeout" in call.error_json

    def test_created_at_is_set(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test that created_at timestamp is automatically set."""
        call = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Test"}),
            response_data=RawCallPayload({"response": "Test"}),
        )

        assert call.created_at is not None

    def test_request_hash_is_deterministic(self, landscape_factory: RecorderFactory, state_id: str) -> None:
        """Test that the same request data produces the same hash."""
        request_data = {"model": "gpt-4", "prompt": "Hello, world!"}

        call1 = landscape_factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(landscape_factory, state_id),
            work_item=_state_claim(landscape_factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload({"response": "Hi!"}),
        )

        # Create another state for second call
        schema = SchemaConfig.from_dict({"mode": "observed"})
        run = landscape_factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = landscape_factory.data_flow.register_node(
            coordination_token=leader_coordination_token(landscape_factory, run.run_id),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=schema,
        )
        _, token = landscape_factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(landscape_factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"input": "test"},
            source_row_index=0,
            ingest_sequence=0,
        )
        state2 = landscape_factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=node.node_id,
            member_token=leader_coordination_token(landscape_factory, run.run_id).membership,
            step_index=0,
            input_data={"input": "test"},
        )

        call2 = landscape_factory.execution.record_call(
            state_id=state2.state_id,
            member_token=_state_member(landscape_factory, state2.state_id),
            work_item=_state_claim(landscape_factory, state2.state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload(request_data),  # Same request data
            response_data=RawCallPayload({"response": "Hello!"}),  # Different response
        )

        # Same request should produce same hash
        assert call1.request_hash == call2.request_hash
        # Different response should produce different hash
        assert call1.response_hash != call2.response_hash


class TestCallPayloadPersistence:
    """Tests for auto-persist behavior with payload store.

    When a payload store is configured, record_call should automatically
    persist request/response data and populate the refs. This enables
    replay/verify modes to retrieve the original payloads.
    """

    def _create_state(self, factory: RecorderFactory) -> str:
        """Helper to create a node state for attaching calls."""
        schema = SchemaConfig.from_dict({"mode": "observed"})
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=schema,
        )
        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"input": "test"},
            source_row_index=0,
            ingest_sequence=0,
        )
        state = factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=node.node_id,
            member_token=leader_coordination_token(factory, run.run_id).membership,
            step_index=0,
            input_data={"input": "test"},
        )
        return state.state_id

    def test_auto_persist_response_when_payload_store_configured(self, managed_call: _ManagedCall) -> None:
        """When payload store exists, response_data is auto-persisted and ref populated."""
        factory = managed_call.factory
        response_data = {"content": "Hello!", "model": "gpt-4"}
        call = factory.execution.record_call(
            state_id=managed_call.state_id,
            member_token=managed_call.member,
            work_item=managed_call.claim,
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Hi"}),
            response_data=RawCallPayload(response_data),
        )

        # response_ref should be automatically populated
        assert call.response_ref is not None

        # The response should be retrievable
        result = factory.execution.get_call_response_data(call.call_id)
        assert result.state == CallDataState.AVAILABLE
        assert result.data is not None
        assert dict(result.data) == response_data

    def test_auto_persist_request_when_payload_store_configured(self, managed_call: _ManagedCall) -> None:
        """When payload store exists, request_data is auto-persisted and ref populated."""
        factory = managed_call.factory
        request_data = {"model": "gpt-4", "prompt": "Hello, world!"}
        call = factory.execution.record_call(
            state_id=managed_call.state_id,
            member_token=managed_call.member,
            work_item=managed_call.claim,
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload({"content": "Hi!"}),
        )

        assert call.request_ref is not None
        assert factory.execution.get_call_request_data(call.call_id).data == request_data

    def test_no_auto_persist_without_payload_store(self) -> None:
        """Without payload store, refs remain None."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)  # No payload store
        state_id = self._create_state(factory)

        call = factory.execution.record_call(
            state_id=state_id,
            member_token=_state_member(factory, state_id),
            work_item=_state_claim(factory, state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Hi"}),
            response_data=RawCallPayload({"content": "Hello!"}),
        )

        # Without payload store, refs should remain None
        assert call.request_ref is None
        assert call.response_ref is None

        # get_call_response_data should indicate hash-only (no payload store)
        result = factory.execution.get_call_response_data(call.call_id)
        assert result.state == CallDataState.HASH_ONLY
        assert result.data is None

    def test_explicit_ref_not_overwritten(self, managed_call: _ManagedCall) -> None:
        """If caller provides explicit ref, it should not be overwritten."""
        factory = managed_call.factory
        explicit_ref = managed_call.store.store(b'{"content":"Hello!"}')
        phases = []

        @event.listens_for(managed_call.store.db.engine, "after_execute")
        def capture(conn: Connection, statement: object, *args: object) -> None:
            if isinstance(statement, Insert | Update) and statement.table is calls_table:
                phases.append(tuple(conn.execute(select(calls_table.c.request_ref, calls_table.c.response_ref)).one()))

        call = factory.execution.record_call(
            state_id=managed_call.state_id,
            member_token=managed_call.member,
            work_item=managed_call.claim,
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "Hi"}),
            response_data=RawCallPayload({"content": "Hello!"}),
            response_ref=explicit_ref,  # Caller provides explicit ref
        )

        before = owner_uses(managed_call.store.db, "RUN", managed_call.store.run_id)
        assert phases == [(None, explicit_ref), (stable_hash({"prompt": "Hi"}), explicit_ref)]
        assert call.response_ref == explicit_ref
        assert factory.execution.get_call_response_data(call.call_id).data == {"content": "Hello!"}
        prefix = stable_hash((managed_call.store.run_id, "calls", call.call_id))
        assert before == owner_uses(managed_call.store.db, "RUN", managed_call.store.run_id)
        assert {(site, digest) for _, _, _, _, site, digest in before if site.startswith(prefix)} == {
            (prefix + stable_hash("request_ref"), stable_hash({"prompt": "Hi"})),
            (prefix + stable_hash("response_ref"), explicit_ref),
        }

    def test_error_call_without_response_no_ref(self, managed_call: _ManagedCall) -> None:
        """Error calls without response_data should not have response_ref."""
        factory = managed_call.factory
        call = factory.execution.record_call(
            effect_class=CallEffect.READS,
            state_id=managed_call.state_id,
            member_token=managed_call.member,
            work_item=managed_call.claim,
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.ERROR,
            request_data=RawCallPayload({"url": "https://api.example.com"}),
            # No response_data - request failed before response
            error=RawCallPayload({"type": "ConnectionError", "message": "Connection refused"}),
        )

        # request_ref should be populated (we have request_data)
        assert call.request_ref is not None
        # response_ref should be None (no response_data)
        assert call.response_ref is None


class TestFindCallByRequestHashRunIsolation:
    """Tests for cross-run isolation in find_call_by_request_hash.

    These tests verify that find_call_by_request_hash returns calls from the
    correct run when the same node_id is reused across multiple runs. This is
    critical for replay mode correctness.

    Background: The nodes table has composite PK (node_id, run_id). When the
    same pipeline runs twice, node_ids are reused. Queries must filter by
    run_id to avoid returning calls from the wrong run.
    """

    def _create_run_with_call(
        self,
        factory: RecorderFactory,
        node_id: str,
        request_data: RawCallPayload,
        response_data: RawCallPayload,
    ) -> tuple[str, str]:
        """Create a run with a transform node and an LLM call.

        Args:
            factory: RecorderFactory instance
            node_id: Node ID to use (for testing reuse across runs)
            request_data: Request data for the call
            response_data: Response data for the call

        Returns:
            Tuple of (run_id, call_id)
        """
        schema = SchemaConfig.from_dict({"mode": "observed"})
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # Register node with specified node_id
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=schema,
            node_id=node_id,  # Explicit node_id for collision testing
        )

        # Create row, token, and state
        _, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"input": "test"},
            source_row_index=0,
            ingest_sequence=0,
        )
        state = factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=node.node_id,
            member_token=leader_coordination_token(factory, run.run_id).membership,
            step_index=0,
            input_data={"input": "test"},
        )

        # Record the call
        call = factory.execution.record_call(
            state_id=state.state_id,
            member_token=_state_member(factory, state.state_id),
            work_item=_state_claim(factory, state.state_id),
            call_index=0,
            call_type=CallType.LLM,
            status=CallStatus.SUCCESS,
            request_data=request_data,
            response_data=response_data,
        )

        return run.run_id, call.call_id

    def test_find_call_returns_call_from_correct_run_with_same_node_ids(self) -> None:
        """find_call_by_request_hash returns call from requested run only.

        Scenario:
        - Run A: node_id="llm_1", call with request_hash=H
        - Run B: node_id="llm_1" (SAME), call with request_hash=H (SAME)
        - Query for Run B should return Run B's call, NOT Run A's

        This tests the critical cross-run isolation requirement.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)

        # Identical request data = same request_hash
        request_data = {"model": "gpt-4", "prompt": "Hello"}
        node_id = "shared_llm_transform_1"

        # Create Run A with call
        _run_a_id, call_a_id = self._create_run_with_call(
            factory,
            node_id=node_id,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload({"content": "Response from Run A"}),
        )

        # Create Run B with call (same node_id, same request_hash)
        run_b_id, call_b_id = self._create_run_with_call(
            factory,
            node_id=node_id,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload({"content": "Response from Run B"}),
        )

        # Compute request hash for lookup
        from elspeth.core.canonical import stable_hash

        request_hash = stable_hash(request_data)

        # Query for Run B's call
        result = factory.execution.find_call_by_request_hash(
            run_id=run_b_id,
            call_type=CallType.LLM,
            request_hash=request_hash,
        )

        # CRITICAL: Must return Run B's call, not Run A's
        assert result is not None, "Should find call in Run B"
        assert result.call_id == call_b_id, (
            f"Should return Run B's call ({call_b_id}), but got {result.call_id} (Run A's call is {call_a_id})"
        )

    def test_find_call_returns_none_when_only_other_run_has_call(self) -> None:
        """find_call_by_request_hash returns None if call only exists in other run.

        Scenario:
        - Run A: node_id="llm_1", call with request_hash=H
        - Run B: node_id="llm_1" (SAME), NO calls
        - Query for Run B should return None, not Run A's call

        This ensures run isolation is complete (not just filtering).
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)

        request_data = {"model": "gpt-4", "prompt": "Hello"}
        node_id = "shared_llm_transform_1"

        # Create Run A with call
        _run_a_id, _ = self._create_run_with_call(
            factory,
            node_id=node_id,
            request_data=RawCallPayload(request_data),
            response_data=RawCallPayload({"content": "Response from Run A"}),
        )

        # Create Run B WITHOUT any calls (just the node)
        schema = SchemaConfig.from_dict({"mode": "observed"})
        run_b = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_b.run_id),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=schema,
            node_id=node_id,
        )

        # Compute request hash for lookup
        from elspeth.core.canonical import stable_hash

        request_hash = stable_hash(request_data)

        # Query for Run B's call (should not find Run A's)
        result = factory.execution.find_call_by_request_hash(
            run_id=run_b.run_id,
            call_type=CallType.LLM,
            request_hash=request_hash,
        )

        # CRITICAL: Must return None, not Run A's call
        assert result is None, f"Should return None for Run B (no calls), but got call_id={result.call_id if result else 'N/A'}"
