from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from functools import partial

import pytest
from sqlalchemy import select

from elspeth.contracts import Call, CallStatus, CallType, FrameworkBugError, NodeType
from elspeth.contracts.call_data import HTTPCallError, LLMCallError, RawCallPayload
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, SchedulerLeaseLostError
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.payload_store import IntegrityError as PayloadIntegrityError
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.sink_effect_timing import MemberCallTiming
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.row_data import CallDataResult, CallDataState
from elspeth.core.landscape.schema import calls_table, operations_table, run_workers_table, token_work_items_table
from tests.fixtures.landscape import (
    claim_test_work_item,
    leader_coordination_token,
    make_factory,
    make_landscape_db,
    make_recorder_with_run,
    register_test_node,
)
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.state_engine import StateEngineImage, capture_state_engine_image


def _claim_state(factory: RecorderFactory, state_id: str, *, member_token: WorkerMembershipToken) -> TokenWorkItem:
    state = factory.execution.get_node_state(state_id)
    assert state is not None
    return claim_test_work_item(
        factory,
        member_token=member_token,
        token_id=state.token_id,
        node_id=state.node_id,
        step_index=state.step_index,
    )


class _IntegrityFailingPayloadStore:
    def __init__(self, content_ref: str, retrieve_error: Exception) -> None:
        self.content_ref = content_ref
        self.retrieve_error = retrieve_error
        self.stored_payloads: list[bytes] = []

    def store(self, content: bytes) -> str:
        self.stored_payloads.append(content)
        return self.content_ref

    def retrieve(self, content_hash: str) -> bytes:
        raise self.retrieve_error

    def exists(self, content_hash: str) -> bool:
        return content_hash == self.content_ref

    def delete(self, content_hash: str) -> bool:
        return False


def _setup(*, run_id: str = "run-1") -> tuple[LandscapeDB, RecorderFactory, str]:
    """Create DB, factory, run, nodes, row, token, and node_state. Returns (db, factory, state_id)."""
    setup = make_recorder_with_run(run_id=run_id, source_node_id="source-0", source_plugin_name="csv")
    db, factory, run_id_ = setup.db, setup.factory, setup.run_id
    register_test_node(factory.data_flow, run_id_, "transform-1", plugin_name="transform")
    factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"name": "test"},
        row_id="row-1",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader_coordination_token(factory, run_id_),
        token_id="tok-1",
    )
    state = factory.execution.begin_node_state(
        "tok-1", "transform-1", 0, {"name": "test"}, state_id="state-1", member_token=leader_coordination_token(factory, run_id_).membership
    )
    return db, factory, state.state_id


def _setup_no_store(*, run_id: str = "run-1") -> tuple[LandscapeDB, RecorderFactory, str]:
    """Like _setup() but with NO payload store.

    Use for tests that specifically verify "hash only, no store" code paths.
    make_recorder_with_run() defaults to MockPayloadStore (required for expand/coalesce),
    so those tests need an explicitly storeless factory.
    """
    db = make_landscape_db()
    factory = RecorderFactory(db)  # No payload store
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    register_test_node(factory.data_flow, run_id, "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
    register_test_node(factory.data_flow, run_id, "transform-1", plugin_name="transform")
    factory.data_flow.create_row_with_token(
        "source-0",
        0,
        {"name": "test"},
        row_id="row-1",
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader_coordination_token(factory, run_id),
        token_id="tok-1",
    )
    state = factory.execution.begin_node_state(
        "tok-1", "transform-1", 0, {"name": "test"}, state_id="state-1", member_token=leader_coordination_token(factory, run_id).membership
    )
    return db, factory, state.state_id


def _setup_with_operation(
    *,
    run_id: str = "run-1",
) -> tuple[LandscapeDB, RecorderFactory, str, str]:
    """Create DB, factory, run, source node, and a source_load operation. Returns (db, factory, state_id, operation_id)."""
    db, factory, state_id = _setup(run_id=run_id)
    op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, run_id))
    return db, factory, state_id, op.operation_id


type _CallAccess = tuple[LandscapeDB, Callable[..., Call], Callable[[], list[Call]]]


@pytest.fixture(params=["state", "operation"])
def limiter_calls(request: pytest.FixtureRequest) -> Iterator[_CallAccess]:
    """Use the real writers, claims and loaders for both parent types."""
    db, factory, state_id, operation_id = _setup_with_operation()
    with closing(db):
        leader = leader_coordination_token(factory, "run-1")
        if request.param == "state":
            record = partial(
                factory.execution.record_call,
                state_id=state_id,
                call_index=0,
                member_token=leader.membership,
                work_item=_claim_state(factory, state_id, member_token=leader.membership),
            )
            read = partial(factory.query.get_calls, state_id)
        else:
            record = partial(factory.execution.record_operation_call, operation_id=operation_id, coordination_token=leader)
            read = partial(factory.execution.get_operation_calls, operation_id)
        yield db, partial(record, request_data=RawCallPayload({"model": "test"}), status=CallStatus.ERROR), read


@pytest.mark.parametrize("call_type", [CallType.HTTP, CallType.HTTP_REDIRECT, CallType.LLM])
@pytest.mark.parametrize("wait", [None, 125.0])
def test_header_refusal_retains_only_measured_wait(limiter_calls: _CallAccess, call_type: CallType, wait: float | None) -> None:
    db, record, read = limiter_calls
    error = (
        LLMCallError.invalid_header()
        if call_type is CallType.LLM
        else HTTPCallError(type=InvalidHTTPHeaderValue.code, message=InvalidHTTPHeaderValue.message, request_sent=False)
    )
    call = record(call_type=call_type, error=error, limiter_wait_ms=wait)
    [loaded] = read()
    assert loaded.latency_ms is None
    assert loaded.limiter_wait_ms == wait
    assert loaded.error_json == canonical_json(error.to_dict())
    with db.write_connection() as conn:
        conn.execute(calls_table.update().where(calls_table.c.call_id == call.call_id).values(latency_ms=0.0))
    with pytest.raises(AuditIntegrityError, match="header refusal"):
        read()


@pytest.mark.parametrize(
    "change",
    [
        {"latency_ms": 0.0},
        {"response_ref": "response"},
        {"response_data": RawCallPayload({})},
        {"token_usage": TokenUsage(prompt_tokens=0)},
        {"call_type": CallType.HTTP},
        {"status": CallStatus.SUCCESS},
        {"error": RawCallPayload({**LLMCallError.invalid_header().to_dict(), "request_sent": 0})},
        {"error": RawCallPayload({**LLMCallError.invalid_header().to_dict(), "retryable": 0})},
    ],
)
def test_inconsistent_header_refusal_never_inserted(limiter_calls: _CallAccess, change: dict[str, object]) -> None:
    db, record, _ = limiter_calls
    kwargs = {"call_type": CallType.LLM, "error": LLMCallError.invalid_header(), **change}
    with pytest.raises(AuditIntegrityError, match="header refusal"):
        record(**kwargs)
    with db.read_only_connection() as conn:
        assert conn.execute(select(calls_table.c.call_id)).all() == []


@pytest.mark.parametrize("defect", [None, "no_latency", "usage", "response", "wrong_type", "wrong_leaf", "no_prior_attempt"])
def test_header_refusal_after_throttling_requires_prior_provider_evidence(limiter_calls: _CallAccess, defect: str | None) -> None:
    db, record, read = limiter_calls
    error = {
        "type": "HeaderRetryNotSent",
        "request_sent": True,
        "prior_statuses": [] if defect == "no_prior_attempt" else [429, 503],
        "retry": HTTPCallError.interrupted_before_send().to_dict() if defect == "wrong_leaf" else HTTPCallError.invalid_header().to_dict(),
    }
    write = partial(
        record,
        call_type=CallType.LLM if defect in ("usage", "wrong_type") else CallType.HTTP,
        error=RawCallPayload(error),
        latency_ms=None if defect == "no_latency" else 75.0,
        limiter_wait_ms=None,
        response_ref="response" if defect == "response" else None,
        token_usage=TokenUsage(prompt_tokens=1) if defect == "usage" else TokenUsage(),
    )
    if defect is None:
        write()
        [loaded] = read()
        assert (loaded.latency_ms, loaded.limiter_wait_ms) == (75.0, None)
        assert loaded.error_json == canonical_json(error)
    else:
        with pytest.raises(AuditIntegrityError):
            write()
        with db.read_only_connection() as conn:
            assert conn.execute(select(calls_table.c.call_id)).all() == []


class TestCallLimiterOutcome:
    @pytest.mark.parametrize(
        "defect",
        [
            "missing_wait",
            "zero_latency",
            "reported_zero",
            "aggregate_usage",
            "response_data",
            "response_ref",
            "success",
            "http_shape",
            "wrong_type",
            "interrupted_wait",
            "interrupted_usage",
            "interrupted_flag",
            "interrupted_sent_flag",
        ],
    )
    def test_inconsistent_outcome_rejected_before_insert(self, limiter_calls: _CallAccess, defect: str) -> None:
        db, record, _ = limiter_calls
        refusal = LimiterWaitExceeded("provider", 0.125)
        error = LLMCallError.from_limiter_refusal(refusal)
        changes: dict[str, object] = {
            "missing_wait": {"limiter_wait_ms": None},
            "zero_latency": {"latency_ms": 0.0},
            "reported_zero": {"token_usage": TokenUsage(prompt_tokens=0)},
            "aggregate_usage": {"token_usage": TokenUsage(reported_total=1)},
            "response_data": {"response_data": RawCallPayload({"choices": []})},
            "response_ref": {"response_ref": "response"},
            "success": {"status": CallStatus.SUCCESS},
            "http_shape": {"error": HTTPCallError.from_limiter_refusal(refusal)},
            "wrong_type": {"call_type": CallType.SQL, "error": HTTPCallError.from_limiter_refusal(refusal)},
            "interrupted_wait": {"error": LLMCallError.interrupted_before_send(), "limiter_wait_ms": None},
            "interrupted_usage": {"error": LLMCallError.interrupted_before_send(), "token_usage": TokenUsage(reasoning_tokens=0)},
            "interrupted_flag": {"error": RawCallPayload({**LLMCallError.interrupted_before_send().to_dict(), "retryable": 0})},
            "interrupted_sent_flag": {"error": RawCallPayload({**LLMCallError.interrupted_before_send().to_dict(), "request_sent": 0})},
        }[defect]
        kwargs = {"call_type": CallType.LLM, "error": error, "limiter_wait_ms": 0.0, **changes}
        with pytest.raises(AuditIntegrityError, match="limiter"):
            record(**kwargs)
        # Read SQL directly to distinguish rejection before insert from a
        # returned Call enforcing its invariant after the transaction committed.
        with db.read_only_connection() as conn:
            assert conn.execute(select(calls_table.c.call_id)).all() == []

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("limiter_wait_ms", None),
            ("latency_ms", 0.0),
            ("prompt_tokens", 0),
            ("completion_tokens", 0),
            ("reasoning_tokens", 0),
            ("cached_prompt_tokens", 0),
            ("returned_model", "observed"),
            ("response_ref", "response"),
            ("response_hash", "a" * 64),
            ("status", CallStatus.SUCCESS),
            ("error_json", canonical_json(HTTPCallError.from_limiter_refusal(LimiterWaitExceeded("provider", 0.125)).to_dict())),
        ],
    )
    def test_corrupt_stored_refusal_rejected_on_load(self, limiter_calls: _CallAccess, field: str, value: object) -> None:
        db, record, read = limiter_calls
        call = record(
            call_type=CallType.LLM,
            error=LLMCallError.from_limiter_refusal(LimiterWaitExceeded("provider", 0.125)),
            limiter_wait_ms=0.0,
        )
        [loaded] = read()
        assert (loaded.limiter_wait_ms, loaded.latency_ms) == (0.0, None)
        with db.write_connection() as conn:
            conn.execute(calls_table.update().where(calls_table.c.call_id == call.call_id).values({field: value}))
        with pytest.raises(AuditIntegrityError, match="limiter"):
            read()

    @pytest.mark.parametrize("error_json", ['{"type":"LimiterWaitExceeded","type":"other"}', "[]", "{"])
    def test_malformed_stored_error_cannot_hide_refusal(self, limiter_calls: _CallAccess, error_json: str) -> None:
        db, record, read = limiter_calls
        call = record(
            call_type=CallType.HTTP,
            error=HTTPCallError.from_limiter_refusal(LimiterWaitExceeded("provider", 0.125)),
            limiter_wait_ms=0.0,
        )
        with db.write_connection() as conn:
            conn.execute(calls_table.update().where(calls_table.c.call_id == call.call_id).values(error_json=error_json))
        with pytest.raises(AuditIntegrityError, match="Stored call error evidence"):
            read()

    @pytest.mark.parametrize(
        ("call_type", "error"),
        [
            (CallType.HTTP, HTTPCallError.interrupted_before_send()),
            (CallType.HTTP_REDIRECT, HTTPCallError.interrupted_before_send()),
            (CallType.HTTP_REDIRECT, HTTPCallError.from_limiter_refusal(LimiterWaitExceeded("provider", 0.125))),
        ],
    )
    def test_unsent_http_cannot_retain_response(self, limiter_calls: _CallAccess, call_type: CallType, error: HTTPCallError) -> None:
        db, record, read = limiter_calls
        write = partial(record, call_type=call_type, error=error, limiter_wait_ms=0.0)
        with pytest.raises(AuditIntegrityError, match="limiter"):
            write(response_data=RawCallPayload({"status_code": 200}))
        with db.read_only_connection() as conn:
            assert conn.execute(select(calls_table.c.call_id)).all() == []
        call = write()
        with db.write_connection() as conn:
            conn.execute(calls_table.update().where(calls_table.c.call_id == call.call_id).values(response_ref="response"))
        with pytest.raises(AuditIntegrityError, match="limiter"):
            read()

    @pytest.mark.parametrize("call_type", [CallType.LLM, CallType.HTTP, CallType.HTTP_REDIRECT])
    @pytest.mark.parametrize("interrupted", [False, True])
    def test_zero_wait_no_send_round_trip(self, limiter_calls: _CallAccess, call_type: CallType, interrupted: bool) -> None:
        _, record, read = limiter_calls
        error_type = LLMCallError if call_type is CallType.LLM else HTTPCallError
        error = (
            error_type.interrupted_before_send() if interrupted else error_type.from_limiter_refusal(LimiterWaitExceeded("provider", 0.125))
        )
        call = record(call_type=call_type, error=error, limiter_wait_ms=0.0)
        [loaded] = read()
        assert loaded.error_json == call.error_json == canonical_json(error.to_dict())
        assert (loaded.limiter_wait_ms, loaded.latency_ms) == (0.0, None)

    def test_textract_local_zero_attempt_metadata_is_retained(self, limiter_calls: _CallAccess) -> None:
        _, record, read = limiter_calls
        metadata = RawCallPayload({"operation": "start_document_analysis", "status": "rate_limiter_refusal", "attempts": 0})
        record(
            call_type=CallType.HTTP,
            error=HTTPCallError.from_limiter_refusal(LimiterWaitExceeded("textract", 0.125)),
            limiter_wait_ms=125.0,
            response_data=metadata,
        )
        [loaded] = read()
        assert loaded.response_hash == stable_hash(metadata.to_dict())
        assert (loaded.limiter_wait_ms, loaded.latency_ms) == (125.0, None)

    def test_interrupted_send_is_a_provider_attempt(self, limiter_calls: _CallAccess) -> None:
        _, record, read = limiter_calls
        error = HTTPCallError(type="InterruptedError", message="Redirect interrupted", status_code=302, request_sent=True)
        record(call_type=CallType.HTTP, error=error, latency_ms=32.0)
        [loaded] = read()
        assert (loaded.limiter_wait_ms, loaded.latency_ms) == (None, 32.0)

    @pytest.mark.parametrize("defect", [None, "latency", "wait", "statuses"])
    def test_prior_provider_attempts_require_both_measurements(self, limiter_calls: _CallAccess, defect: str | None) -> None:
        _, record, read = limiter_calls
        measured = MemberCallTiming(latency_ms=75.0, limiter_wait_ms=125.0, statuses=(429,))
        error = measured.admission_failure(LimiterWaitExceeded("dataverse", 0.125))
        if defect == "statuses":
            error["prior_statuses"] = []
        write = partial(
            record,
            call_type=CallType.HTTP,
            error=RawCallPayload(error),
            latency_ms=None if defect == "latency" else measured.latency_ms,
            limiter_wait_ms=None if defect == "wait" else measured.limiter_wait_ms,
        )
        if defect is None:
            write()
            [loaded] = read()
            assert (loaded.limiter_wait_ms, loaded.latency_ms) == (125.0, 75.0)
        else:
            with pytest.raises(AuditIntegrityError):
                write()
            assert read() == []


class TestAllocateCallIndex:
    """Tests for thread-safe call index allocation per node_state."""

    def test_sequential_allocation_starts_at_zero(self):
        _db, factory, state_id = _setup()

        idx0 = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        idx1 = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        idx2 = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert idx0 == 0
        assert idx1 == 1
        assert idx2 == 2

    def test_independent_per_state_id(self):
        setup = make_recorder_with_run(run_id="run-1", source_node_id="source-0", source_plugin_name="csv")
        factory, run_id = setup.factory, setup.run_id
        register_test_node(factory.data_flow, run_id, "transform-1", plugin_name="t1")
        register_test_node(factory.data_flow, run_id, "transform-2", plugin_name="t2")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"x": 1},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run_id),
            token_id="tok-a",
        )
        factory.data_flow.create_token("row-1", token_id="tok-b", coordination_token=leader_coordination_token(factory, "run-1"))
        state_a = factory.execution.begin_node_state(
            "tok-a", "transform-1", 0, {"x": 1}, state_id="state-a", member_token=leader_coordination_token(factory, run_id).membership
        )
        state_b = factory.execution.begin_node_state(
            "tok-b", "transform-2", 0, {"x": 1}, state_id="state-b", member_token=leader_coordination_token(factory, run_id).membership
        )

        assert (
            factory.execution.allocate_call_index(
                state_a.state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_a.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            == 0
        )
        assert (
            factory.execution.allocate_call_index(
                state_b.state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_b.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            == 0
        )
        assert (
            factory.execution.allocate_call_index(
                state_a.state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_a.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            == 1
        )
        assert (
            factory.execution.allocate_call_index(
                state_b.state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_b.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            == 1
        )

    def test_single_allocation(self):
        _db, factory, state_id = _setup()

        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert idx == 0

    def test_seeds_from_database_on_factory_recreation(self):
        """Simulate resume: new factory on same DB continues call indices."""
        db, factory, state_id = _setup()

        # Record 3 calls with the first factory
        for i in range(3):
            idx = factory.execution.allocate_call_index(
                state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            factory.execution.record_call(
                state_id,
                idx,
                CallType.LLM,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"i": i}),
                response_data=RawCallPayload({"r": i}),
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )

        # Create a NEW factory on the same DB (simulates resume)
        factory2 = make_factory(db)

        # New factory should seed from DB and continue at index 3
        idx = factory2.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory2, "run-1").membership,
            work_item=_claim_state(factory2, state_id, member_token=leader_coordination_token(factory2, "run-1").membership),
        )
        assert idx == 3

        idx = factory2.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory2, "run-1").membership,
            work_item=_claim_state(factory2, state_id, member_token=leader_coordination_token(factory2, "run-1").membership),
        )
        assert idx == 4

    def test_collision_remap_advances_local_state_counter(self):
        """A DB-remapped allocation advances the losing recorder's cache."""
        db, first, state_id = _setup()
        second = make_factory(db)
        first_index = first.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(first, "run-1").membership,
            work_item=_claim_state(first, state_id, member_token=leader_coordination_token(first, "run-1").membership),
        )
        second_index = second.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(second, "run-1").membership,
            work_item=_claim_state(second, state_id, member_token=leader_coordination_token(second, "run-1").membership),
        )
        assert (first_index, second_index) == (0, 0)

        first.execution.record_call(
            state_id,
            first_index,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"worker": "first"}),
            member_token=leader_coordination_token(first, "run-1").membership,
            work_item=_claim_state(first, state_id, member_token=leader_coordination_token(first, "run-1").membership),
        )
        remapped = second.execution.record_call(
            state_id,
            second_index,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"worker": "second"}),
            member_token=leader_coordination_token(second, "run-1").membership,
            work_item=_claim_state(second, state_id, member_token=leader_coordination_token(second, "run-1").membership),
        )

        assert remapped.call_index == 1
        assert (
            second.execution.allocate_call_index(
                state_id,
                member_token=leader_coordination_token(second, "run-1").membership,
                work_item=_claim_state(second, state_id, member_token=leader_coordination_token(second, "run-1").membership),
            )
            == 2
        )

    def test_seeds_operation_call_index_on_factory_recreation(self):
        """Simulate resume: new factory seeds operation call indices from DB."""
        db, factory, _state_id, operation_id = _setup_with_operation()

        # Record 2 calls via the first factory
        for _i in range(2):
            factory.execution.record_operation_call(
                operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"url": "https://example.com"}),
                response_data=RawCallPayload({"status": 200}),
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

        # Create a NEW factory on the same DB (simulates resume)
        factory2 = make_factory(db)

        # New factory should seed from DB and continue at index 2
        idx = factory2.execution.allocate_operation_call_index(
            operation_id, coordination_token=leader_coordination_token(factory2, "run-1")
        )
        assert idx == 2

    def test_collision_remap_advances_local_operation_counter(self):
        """Operation-call remapping also advances the losing recorder cache."""
        db, first, _state_id, operation_id = _setup_with_operation()
        second = make_factory(db)
        first_index = first.execution.allocate_operation_call_index(
            operation_id, coordination_token=leader_coordination_token(first, "run-1")
        )
        second_index = second.execution.allocate_operation_call_index(
            operation_id, coordination_token=leader_coordination_token(second, "run-1")
        )
        assert (first_index, second_index) == (0, 0)

        first.execution.record_operation_call(
            operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"worker": "first"}),
            call_index=first_index,
            coordination_token=leader_coordination_token(first, "run-1"),
        )
        remapped = second.execution.record_operation_call(
            operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"worker": "second"}),
            call_index=second_index,
            coordination_token=leader_coordination_token(second, "run-1"),
        )

        assert remapped.call_index == 1
        assert (
            second.execution.allocate_operation_call_index(operation_id, coordination_token=leader_coordination_token(second, "run-1")) == 2
        )

    def test_governed_call_identity_survives_operation_index_remapping(self):
        """A concurrent recorder must not sever the durable quota binding."""
        db, first, _state_id, operation_id = _setup_with_operation()
        second = make_factory(db)
        first_index = first.execution.allocate_operation_call_index(
            operation_id, coordination_token=leader_coordination_token(first, "run-1")
        )
        second_index = second.execution.allocate_operation_call_index(
            operation_id, coordination_token=leader_coordination_token(second, "run-1")
        )
        assert first_index == second_index == 0
        for factory, index, attempt_id in ((first, first_index, "attempt-first"), (second, second_index, "attempt-second")):
            call = factory.execution.record_operation_call(
                operation_id,
                CallType.LLM,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"worker": attempt_id}),
                call_index=index,
                call_id=attempt_id,
                coordination_token=leader_coordination_token(factory, "run-1"),
            )
            assert call.call_id == attempt_id
        assert [(call.call_index, call.call_id) for call in second.execution.get_operation_calls(operation_id)] == [
            (0, "attempt-first"),
            (1, "attempt-second"),
        ]

    def test_fresh_state_id_starts_at_zero_with_db_seeding(self):
        """A state_id with no DB entries still starts at 0."""
        _db, factory, state_id = _setup()

        # A real parent state with no recorded calls seeds at zero.
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        assert idx == 0

    def test_missing_state_rejects_allocation_with_valid_claim(self):
        _db, factory, state_id = _setup()
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = _claim_state(factory, state_id, member_token=member_token)

        with pytest.raises(AuditIntegrityError, match="call parent state"):
            factory.execution.allocate_call_index("missing-state", member_token=member_token, work_item=work_item)

        assert factory.query.get_calls(state_id) == []


class TestRecordCall:
    """Tests for recording external calls linked to a node_state."""

    def test_rejects_bool_call_index_before_inserting_audit_row(self):
        _db, factory, state_id = _setup()

        with pytest.raises(FrameworkBugError, match="call_index must be an exact integer"):
            factory.execution.record_call(
                state_id,
                True,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"url": "https://example.com"}),
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )

        assert factory.query.get_calls(state_id) == []

    def test_creates_call_with_request_hash(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            latency_ms=42,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.call_id is not None
        assert call.call_index == 0
        assert call.call_type == CallType.LLM
        assert call.status == CallStatus.SUCCESS
        assert call.request_hash is not None
        assert call.state_id == state_id
        assert call.latency_ms == 42

    def test_roundtrip_via_response_hash(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"url": "https://example.com"}),
            response_data=RawCallPayload({"status": 200}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.response_hash is not None
        assert call.request_hash is not None
        assert call.call_type == CallType.HTTP

    def test_error_call_has_error_json(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.ERROR,
            request_data=RawCallPayload({"prompt": "fail"}),
            error=RawCallPayload({"code": "rate_limit", "message": "Too many requests"}),
            latency_ms=100,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.status == CallStatus.ERROR
        assert call.error_json is not None
        assert "rate_limit" in call.error_json

    def test_call_with_refs(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.SQL,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"query": "SELECT 1"}),
            request_ref="req-ref-abc",
            response_ref="resp-ref-xyz",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.request_ref == "req-ref-abc"
        assert call.response_ref == "resp-ref-xyz"

    def test_call_without_response_data(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.FILESYSTEM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"path": "/tmp/file.txt"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.response_hash is None
        assert call.call_type == CallType.FILESYSTEM

    def test_multiple_calls_on_same_state(self):
        _db, factory, state_id = _setup()

        calls = []
        for i in range(3):
            idx = factory.execution.allocate_call_index(
                state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            call = factory.execution.record_call(
                state_id,
                idx,
                CallType.LLM,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"prompt": f"call-{i}"}),
                response_data=RawCallPayload({"text": f"response-{i}"}),
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            calls.append(call)

        assert [c.call_index for c in calls] == [0, 1, 2]
        assert len({c.call_id for c in calls}) == 3


class TestBeginOperation:
    """Tests for beginning source/sink operations."""

    def test_creates_operation_with_open_status(self):
        _db, factory, _state_id = _setup()

        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        assert op.operation_id is not None
        assert op.run_id == "run-1"
        assert op.node_id == "source-0"
        assert op.operation_type == "source_load"
        assert op.status == "open"
        assert op.started_at is not None
        assert op.completed_at is None

    def test_generates_unique_ids(self):
        _db, factory, _state_id = _setup()

        op1 = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        op2 = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        assert op1.operation_id != op2.operation_id

    def test_sink_write_operation(self):
        setup = make_recorder_with_run(run_id="run-1")
        factory, run_id = setup.factory, setup.run_id
        register_test_node(factory.data_flow, run_id, "sink-0", node_type=NodeType.SINK, plugin_name="csv_sink")

        op = factory.execution.begin_operation("sink-0", "sink_write", coordination_token=leader_coordination_token(factory, run_id))

        assert op.operation_type == "sink_write"
        assert op.status == "open"

    def test_operation_with_input_data(self):
        _db, factory, _state_id = _setup()

        op = factory.execution.begin_operation(
            "source-0",
            "source_load",
            input_data={"path": "/data/input.csv"},
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        assert op.operation_id is not None
        assert op.status == "open"
        assert op.input_data_hash == stable_hash({"path": "/data/input.csv"})

    def test_operation_without_input_data_has_no_hash(self):
        _db, factory, _state_id = _setup()

        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        assert op.input_data_hash is None
        assert op.input_data_ref is None

    def test_operation_with_empty_input_data_records_hash(self):
        _db, factory, _state_id = _setup()

        op = factory.execution.begin_operation(
            "source-0", "source_load", input_data={}, coordination_token=leader_coordination_token(factory, "run-1")
        )

        assert op.input_data_hash == stable_hash({})

    def test_input_hash_persisted_without_payload_store(self):
        """Hash must be computed even when no payload store is configured."""
        # Use a storeless factory explicitly — make_recorder_with_run defaults to MockPayloadStore
        db = make_landscape_db()
        factory = RecorderFactory(db)  # No payload store
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")

        op = factory.execution.begin_operation(
            "source-0", "source_load", input_data={"file": "data.csv"}, coordination_token=leader_coordination_token(factory, "run-1")
        )

        assert op.input_data_hash == stable_hash({"file": "data.csv"})
        assert op.input_data_ref is None  # No payload store → no ref

        # Verify hash round-trips through the database
        fetched = factory.execution.get_operation(op.operation_id)
        assert fetched.input_data_hash == op.input_data_hash


class TestCompleteOperation:
    """Tests for completing operations with status, output, and error handling."""

    def test_completes_with_status_and_duration(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        factory.execution.complete_operation(
            op_id, "completed", duration_ms=150, coordination_token=leader_coordination_token(factory, "run-1")
        )

        op = factory.execution.get_operation(op_id)
        assert op.status == "completed"
        assert op.completed_at is not None
        assert op.duration_ms == 150

    def test_raises_on_invalid_status_from_db(self):
        db, factory, _state_id, op_id = _setup_with_operation()
        with db.write_connection() as conn:
            conn.execute(operations_table.update().where(operations_table.c.operation_id == op_id).values(status="corrupt"))

        with pytest.raises(AuditIntegrityError, match="status"):
            factory.execution.get_operation(op_id)

    def test_raises_on_invalid_operation_type_from_db(self):
        db, factory, _state_id, op_id = _setup_with_operation()
        with db.write_connection() as conn:
            conn.execute(operations_table.update().where(operations_table.c.operation_id == op_id).values(operation_type="corrupt"))

        with pytest.raises(AuditIntegrityError, match="operation_type"):
            factory.execution.get_operation(op_id)

    def test_completes_with_failure(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        factory.execution.complete_operation(
            op_id, "failed", error="File not found", duration_ms=5, coordination_token=leader_coordination_token(factory, "run-1")
        )

        op = factory.execution.get_operation(op_id)
        assert op.status == "failed"
        assert op.error_message == "File not found"
        assert op.duration_ms == 5

    def test_completes_with_output_data(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        factory.execution.complete_operation(
            op_id,
            "completed",
            output_data={"rows_loaded": 100},
            duration_ms=500,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        op = factory.execution.get_operation(op_id)
        assert op.status == "completed"
        assert op.output_data_hash == stable_hash({"rows_loaded": 100})

    def test_completes_with_empty_output_data_records_hash(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        factory.execution.complete_operation(
            op_id, "completed", output_data={}, duration_ms=500, coordination_token=leader_coordination_token(factory, "run-1")
        )

        op = factory.execution.get_operation(op_id)
        assert op.status == "completed"
        assert op.output_data_hash == stable_hash({})

    def test_output_hash_none_when_no_output_data(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        factory.execution.complete_operation(
            op_id, "completed", duration_ms=150, coordination_token=leader_coordination_token(factory, "run-1")
        )

        op = factory.execution.get_operation(op_id)
        assert op.output_data_hash is None

    def test_output_hash_persisted_without_payload_store(self):
        """Output hash must be computed even when no payload store is configured."""
        # Use a storeless factory explicitly — make_recorder_with_run defaults to MockPayloadStore
        db = make_landscape_db()
        factory = RecorderFactory(db)  # No payload store
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        factory.execution.complete_operation(
            op.operation_id,
            "completed",
            output_data={"count": 42},
            duration_ms=100,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        fetched = factory.execution.get_operation(op.operation_id)
        assert fetched.output_data_hash == stable_hash({"count": 42})
        assert fetched.output_data_ref is None  # No payload store → no ref

    def test_raises_framework_bug_error_for_nonexistent_operation(self):
        _db, factory, _state_id = _setup()

        with pytest.raises(FrameworkBugError):
            factory.execution.complete_operation(
                "nonexistent-op-id", "completed", coordination_token=leader_coordination_token(factory, "run-1")
            )

    def test_raises_framework_bug_error_for_double_complete(self):
        _db, factory, _state_id, op_id = _setup_with_operation()
        factory.execution.complete_operation(
            op_id, "completed", duration_ms=10, coordination_token=leader_coordination_token(factory, "run-1")
        )

        with pytest.raises(FrameworkBugError):
            factory.execution.complete_operation(
                op_id, "completed", duration_ms=20, coordination_token=leader_coordination_token(factory, "run-1")
            )

    def test_no_orphaned_payload_on_double_complete(self, tmp_path):
        """Payload must not be stored when operation is already completed."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        # First completion succeeds
        factory.execution.complete_operation(
            op.operation_id, "completed", duration_ms=10, coordination_token=leader_coordination_token(factory, "run-1")
        )

        # Count payload files before the duplicate attempt
        blobs_before = list(tmp_path.joinpath("payloads").rglob("*"))
        blobs_before = [p for p in blobs_before if p.is_file()]

        # Second completion with output_data must fail without storing a blob
        with pytest.raises(FrameworkBugError):
            factory.execution.complete_operation(
                op.operation_id,
                "completed",
                output_data={"leaked": True},
                duration_ms=20,
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

        blobs_after = list(tmp_path.joinpath("payloads").rglob("*"))
        blobs_after = [p for p in blobs_after if p.is_file()]

        assert len(blobs_after) == len(blobs_before), (
            f"Orphaned payload blob created on duplicate completion: {len(blobs_after) - len(blobs_before)} new blob(s)"
        )

    def test_no_orphaned_payload_on_nonexistent_operation(self, tmp_path):
        """Payload must not be stored when operation_id is invalid."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")

        with pytest.raises(FrameworkBugError):
            factory.execution.complete_operation(
                "nonexistent-op", "completed", output_data={"leaked": True}, coordination_token=leader_coordination_token(factory, "run-1")
            )

        blobs = list(tmp_path.joinpath("payloads").rglob("*"))
        blobs = [p for p in blobs if p.is_file()]
        assert len(blobs) == 0, f"Orphaned payload blob created for nonexistent operation: {len(blobs)} blob(s)"

    def test_output_data_ref_set_with_payload_store(self, tmp_path):
        """When payload store is configured, output_data_ref must be set on success."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        factory.execution.complete_operation(
            op.operation_id,
            "completed",
            output_data={"rows_loaded": 42},
            duration_ms=100,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        completed = factory.execution.get_operation(op.operation_id)
        assert completed.status == "completed"
        assert completed.output_data_ref is not None, "output_data_ref should be set when payload store is configured"
        assert completed.output_data_hash == stable_hash({"rows_loaded": 42}), "output_data_hash should be set alongside ref"

    def test_empty_output_data_ref_set_with_payload_store(self, tmp_path):
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        factory.execution.complete_operation(
            op.operation_id, "completed", output_data={}, duration_ms=100, coordination_token=leader_coordination_token(factory, "run-1")
        )

        completed = factory.execution.get_operation(op.operation_id)
        assert completed.output_data_ref is not None
        assert completed.output_data_hash == stable_hash({})


class TestAllocateOperationCallIndex:
    """Tests for thread-safe operation call index allocation."""

    def test_sequential_allocation_starts_at_zero(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        idx0 = factory.execution.allocate_operation_call_index(op_id, coordination_token=leader_coordination_token(factory, "run-1"))
        idx1 = factory.execution.allocate_operation_call_index(op_id, coordination_token=leader_coordination_token(factory, "run-1"))
        idx2 = factory.execution.allocate_operation_call_index(op_id, coordination_token=leader_coordination_token(factory, "run-1"))

        assert idx0 == 0
        assert idx1 == 1
        assert idx2 == 2

    def test_independent_per_operation_id(self):
        _db, factory, _state_id = _setup()
        op_a = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        op_b = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        assert (
            factory.execution.allocate_operation_call_index(
                op_a.operation_id, coordination_token=leader_coordination_token(factory, "run-1")
            )
            == 0
        )
        assert (
            factory.execution.allocate_operation_call_index(
                op_b.operation_id, coordination_token=leader_coordination_token(factory, "run-1")
            )
            == 0
        )
        assert (
            factory.execution.allocate_operation_call_index(
                op_a.operation_id, coordination_token=leader_coordination_token(factory, "run-1")
            )
            == 1
        )
        assert (
            factory.execution.allocate_operation_call_index(
                op_b.operation_id, coordination_token=leader_coordination_token(factory, "run-1")
            )
            == 1
        )


class TestRecordOperationCall:
    """Tests for recording calls linked to operations rather than node_states."""

    def test_creates_call_linked_to_operation(self):
        _db, factory, _state_id, op_id = _setup_with_operation()
        factory.execution.allocate_operation_call_index(op_id, coordination_token=leader_coordination_token(factory, "run-1"))

        call = factory.execution.record_operation_call(
            op_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"url": "https://api.example.com/data"}),
            response_data=RawCallPayload({"rows": 50}),
            latency_ms=200,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        assert call.call_id is not None
        assert call.call_type == CallType.HTTP
        assert call.status == CallStatus.SUCCESS
        assert call.operation_id == op_id
        assert call.state_id is None
        assert call.request_hash is not None
        assert call.latency_ms == 200

    def test_error_operation_call(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        call = factory.execution.record_operation_call(
            op_id,
            CallType.SQL,
            CallStatus.ERROR,
            request_data=RawCallPayload({"query": "SELECT * FROM missing"}),
            error=RawCallPayload({"code": "table_not_found", "message": "Table does not exist"}),
            latency_ms=3,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        assert call.status == CallStatus.ERROR
        assert call.error_json is not None
        assert "table_not_found" in call.error_json

    def test_operation_call_with_refs(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        call = factory.execution.record_operation_call(
            op_id,
            CallType.FILESYSTEM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"path": "/data/file.csv"}),
            request_ref="req-ref-001",
            response_ref="resp-ref-001",
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        assert call.request_ref == "req-ref-001"
        assert call.response_ref == "resp-ref-001"

    def test_multiple_operation_calls(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        calls = []
        for i in range(3):
            call = factory.execution.record_operation_call(
                op_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"url": f"https://example.com/{i}"}),
                coordination_token=leader_coordination_token(factory, "run-1"),
            )
            calls.append(call)

        assert len(calls) == 3
        assert len({c.call_id for c in calls}) == 3


class TestGetOperation:
    """Tests for retrieving operations by ID."""

    def test_roundtrip(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        op = factory.execution.get_operation(op_id)

        assert op is not None
        assert op.operation_id == op_id
        assert op.run_id == "run-1"
        assert op.node_id == "source-0"
        assert op.operation_type == "source_load"
        assert op.status == "open"

    def test_returns_none_for_unknown_id(self):
        _db, factory, _state_id = _setup()

        op = factory.execution.get_operation("nonexistent-op-id")

        assert op is None

    def test_reflects_completion(self):
        _db, factory, _state_id, op_id = _setup_with_operation()
        factory.execution.complete_operation(
            op_id, "completed", duration_ms=99, coordination_token=leader_coordination_token(factory, "run-1")
        )

        op = factory.execution.get_operation(op_id)

        assert op.status == "completed"
        assert op.duration_ms == 99
        assert op.completed_at is not None


class TestGetOperationCalls:
    """Tests for retrieving calls associated with an operation."""

    def test_returns_calls_ordered_by_call_index(self):
        _db, factory, _state_id, op_id = _setup_with_operation()
        for i in range(3):
            factory.execution.record_operation_call(
                op_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"index": i}),
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

        calls = factory.execution.get_operation_calls(op_id)

        assert len(calls) == 3
        indices = [c.call_index for c in calls]
        assert indices == sorted(indices)

    def test_empty_for_operation_with_no_calls(self):
        _db, factory, _state_id, op_id = _setup_with_operation()

        calls = factory.execution.get_operation_calls(op_id)

        assert calls == []

    def test_does_not_include_state_linked_calls(self):
        _db, factory, state_id, op_id = _setup_with_operation()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "state-call"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        factory.execution.record_operation_call(
            op_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"url": "https://example.com"}),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        op_calls = factory.execution.get_operation_calls(op_id)

        assert len(op_calls) == 1
        assert op_calls[0].call_type == CallType.HTTP


class TestGetOperationsForRun:
    """Tests for retrieving all operations belonging to a run."""

    def test_returns_all_operations_for_run(self):
        _db, factory, _state_id = _setup()
        factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))

        ops = factory.execution.get_operations_for_run("run-1")

        assert len(ops) == 2
        assert all(o.run_id == "run-1" for o in ops)

    def test_empty_for_run_with_no_operations(self):
        _db, factory, _state_id = _setup()

        ops = factory.execution.get_operations_for_run("run-1")

        assert ops == []

    def test_does_not_include_operations_from_other_runs(self):
        db = make_landscape_db()
        factory = make_factory(db)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-a")
        register_test_node(factory.data_flow, "run-a", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-b")
        register_test_node(factory.data_flow, "run-b", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-a"))
        factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-b"))

        ops_a = factory.execution.get_operations_for_run("run-a")
        ops_b = factory.execution.get_operations_for_run("run-b")

        assert len(ops_a) == 1
        assert ops_a[0].run_id == "run-a"
        assert len(ops_b) == 1
        assert ops_b[0].run_id == "run-b"


class TestGetAllOperationCallsForRun:
    """Tests for batch retrieval of all operation-parented calls in a run."""

    def test_returns_all_operation_calls(self):
        _db, factory, _state_id = _setup()
        op1 = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        op2 = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        factory.execution.record_operation_call(
            op1.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"url": "a"}),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        factory.execution.record_operation_call(
            op2.operation_id,
            CallType.SQL,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"query": "b"}),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        all_calls = factory.execution.get_all_operation_calls_for_run("run-1")

        assert len(all_calls) == 2
        call_types = {c.call_type for c in all_calls}
        assert CallType.HTTP in call_types
        assert CallType.SQL in call_types

    def test_empty_when_no_operation_calls(self):
        _db, factory, _state_id = _setup()

        all_calls = factory.execution.get_all_operation_calls_for_run("run-1")

        assert all_calls == []

    def test_does_not_include_state_linked_calls(self):
        _db, factory, state_id = _setup()
        op = factory.execution.begin_operation("source-0", "source_load", coordination_token=leader_coordination_token(factory, "run-1"))
        factory.execution.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"url": "op-call"}),
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "state-call"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        all_calls = factory.execution.get_all_operation_calls_for_run("run-1")

        assert len(all_calls) == 1
        assert all_calls[0].call_type == CallType.HTTP


class TestFindCallByRequestHash:
    """Tests for finding calls by their request hash within a run."""

    def test_finds_call_by_hash(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        original = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "unique-request"}),
            response_data=RawCallPayload({"text": "response"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        found = factory.execution.find_call_by_request_hash("run-1", CallType.LLM, original.request_hash)

        assert found is not None
        assert found.call_id == original.call_id

    def test_returns_none_for_unknown_hash(self):
        _db, factory, _state_id = _setup()

        found = factory.execution.find_call_by_request_hash("run-1", CallType.LLM, "nonexistent-hash")

        assert found is None

    def test_returns_none_for_wrong_call_type(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        original = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "typed-request"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        found = factory.execution.find_call_by_request_hash("run-1", CallType.HTTP, original.request_hash)

        assert found is None

    def test_sequence_index_for_duplicate_hashes(self):
        _db, factory, state_id = _setup()
        same_request = {"prompt": "identical"}
        calls = []
        for _ in range(3):
            idx = factory.execution.allocate_call_index(
                state_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            call = factory.execution.record_call(
                state_id,
                idx,
                CallType.LLM,
                CallStatus.SUCCESS,
                request_data=RawCallPayload(same_request),
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
            )
            calls.append(call)

        found_0 = factory.execution.find_call_by_request_hash("run-1", CallType.LLM, calls[0].request_hash, sequence_index=0)
        found_1 = factory.execution.find_call_by_request_hash("run-1", CallType.LLM, calls[0].request_hash, sequence_index=1)

        assert found_0 is not None
        assert found_1 is not None
        assert found_0.call_id != found_1.call_id


class TestGetCallResponseData:
    """Tests for retrieving response data from the payload store."""

    def test_returns_hash_only_without_payload_store(self):
        """Without a payload store, response_ref is never set but response_hash is — state is HASH_ONLY."""
        _db, factory, state_id = _setup_no_store()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        result = factory.execution.get_call_response_data(call.call_id)

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.HASH_ONLY
        assert result.data is None

    def test_an_integral_double_beyond_2_53_is_read_back_as_that_double(self):
        """Call payloads are canonical JSON; replay reads back the double that was recorded.

        RFC 8785 writes 1e17 as ``100000000000000000``: a plain ``json.loads``
        handed replay an int beyond ±(2**53-1) — a different value type than
        the live call returned, and one canonical hashing refuses
        (review-codexfix-handoffs-r1 F1).
        """
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"filter": {"min": 1e17}}),
            response_data=RawCallPayload({"total": -1e17, "items": [9.99e20]}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        request = factory.execution.get_call_request_data(call.call_id)
        response = factory.execution.get_call_response_data(call.call_id)

        assert request.state == CallDataState.AVAILABLE
        assert response.state == CallDataState.AVAILABLE
        assert request.data == {"filter": {"min": 1e17}}
        assert response.data["total"] == -1e17
        assert list(response.data["items"]) == [9.99e20]
        assert type(request.data["filter"]["min"]) is float
        assert type(response.data["total"]) is float
        assert type(response.data["items"][0]) is float

    def test_returns_never_stored_for_call_without_response(self):
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.ERROR,
            request_data=RawCallPayload({"prompt": "fail"}),
            error=RawCallPayload({"code": "error"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        result = factory.execution.get_call_response_data(call.call_id)

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.NEVER_STORED
        assert result.data is None

    def test_returns_hash_only_when_response_recorded_without_payload_store(self):
        """When response_data is provided but no payload store exists,
        response_hash is set but response_ref is NULL — state should be HASH_ONLY."""
        _db, factory, state_id = _setup_no_store()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        # Precondition: response_hash is set, response_ref is not
        assert call.response_hash is not None
        assert call.response_ref is None

        result = factory.execution.get_call_response_data(call.call_id)

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.HASH_ONLY
        assert result.data is None

    def test_returns_never_stored_for_call_truly_without_response(self):
        """When no response_data is provided at all (e.g., timeout),
        both response_hash and response_ref are NULL — state should be NEVER_STORED."""
        _db, factory, state_id = _setup()
        idx = factory.execution.allocate_call_index(
            state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.ERROR,
            request_data=RawCallPayload({"prompt": "fail"}),
            error=RawCallPayload({"code": "timeout"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        # Precondition: both response_hash and response_ref are None
        assert call.response_hash is None
        assert call.response_ref is None

        result = factory.execution.get_call_response_data(call.call_id)

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.NEVER_STORED
        assert result.data is None

    def test_raises_on_non_dict_response_payload(self, tmp_path):
        """Bug gxan: non-dict JSON must raise AuditIntegrityError."""
        import json

        from elspeth.contracts.errors import AuditIntegrityError
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        # Store a JSON array (not a dict) as the response payload
        list_payload = json.dumps([1, 2, 3]).encode("utf-8")
        response_ref = store.store(list_payload)

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            response_ref=response_ref,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        with pytest.raises(AuditIntegrityError, match="expected JSON object"):
            factory.execution.get_call_response_data(call.call_id)

    def test_raises_when_response_payload_ref_hash_mismatches_audit_row(self, tmp_path):
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        forged_response_ref = store.store(b'{"text":"forged"}')

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            response_ref=forged_response_ref,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.response_hash == stable_hash({"text": "world"})
        with pytest.raises(AuditIntegrityError, match="response payload hash mismatch"):
            factory.execution.get_call_response_data(call.call_id)

    def test_raises_audit_integrity_for_non_finite_response_payload(self, tmp_path):
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        non_finite_response_ref = store.store(b'{"text": NaN}')

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            response_ref=non_finite_response_ref,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        with pytest.raises(AuditIntegrityError, match="Corrupt call response payload"):
            factory.execution.get_call_response_data(call.call_id)

    def test_raises_when_available_response_payload_has_no_audit_hash(self, tmp_path):
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        ref_without_audit_hash = store.store(b'{"text":"orphaned"}')

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_ref=ref_without_audit_hash,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.response_hash is None
        with pytest.raises(AuditIntegrityError, match="without response hash"):
            factory.execution.get_call_response_data(call.call_id)

    def test_returns_response_payload_with_bytes_canonical_hash_domain(self, tmp_path):
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"blob": b"abc"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        assert call.response_hash == call.response_ref
        result = factory.execution.get_call_response_data(call.call_id)

        assert result.state == CallDataState.AVAILABLE
        assert result.data == {"blob": "YWJj"}

    def test_returns_dict_response_payload_successfully(self, tmp_path):
        """Bug gxan: valid dict payload should return correctly."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        result = factory.execution.get_call_response_data(call.call_id)

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.AVAILABLE
        assert result.data is not None
        assert result.data["text"] == "world"

    def test_payload_integrity_error_raises_audit_integrity(self):
        """PayloadIntegrityError (hash mismatch) must translate to AuditIntegrityError with context."""
        db = make_landscape_db()
        payload_store = _IntegrityFailingPayloadStore(
            "sha256-abc123",
            PayloadIntegrityError("hash mismatch: expected abc, got def"),
        )
        factory = RecorderFactory(db, payload_store=payload_store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        with pytest.raises(AuditIntegrityError, match="Payload integrity check failed for call_id="):
            factory.execution.get_call_response_data(call.call_id)

    def test_payload_os_error_message_does_not_expose_backend_details(self):
        db = make_landscape_db()
        payload_store = _IntegrityFailingPayloadStore(
            "sha256-abc123",
            OSError(13, "Permission denied", "/srv/private/payloads/sha256-abc123"),
        )
        factory = RecorderFactory(db, payload_store=payload_store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        with pytest.raises(AuditIntegrityError) as exc_info:
            factory.execution.get_call_response_data(call.call_id)

        message = str(exc_info.value)
        assert message == f"Payload retrieval failed for call_id={call.call_id}: reason=payload_store_os_error"
        assert "ref=sha256-abc123" not in message
        assert "reason=payload_store_os_error" in message
        assert "Permission denied" not in message
        assert "/srv/private/payloads" not in message
        assert "Errno 13" not in message

    def test_call_not_found_for_unknown_id(self):
        """Querying a nonexistent call_id returns CALL_NOT_FOUND."""
        _db, factory, _state_id = _setup()

        result = factory.execution.get_call_response_data("nonexistent-call")

        assert isinstance(result, CallDataResult)
        assert result.state == CallDataState.CALL_NOT_FOUND
        assert result.data is None

    def test_purged_when_payload_removed(self, tmp_path):
        """When the payload store no longer has the file, state is PURGED."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = make_landscape_db()
        store = FilesystemPayloadStore(tmp_path / "payloads")
        factory = RecorderFactory(db, payload_store=store)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-1")
        register_test_node(factory.data_flow, "run-1", "source-0", node_type=NodeType.SOURCE, plugin_name="csv")
        register_test_node(factory.data_flow, "run-1", "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            "source-0",
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-1"),
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1",
            "transform-1",
            0,
            {"name": "test"},
            state_id="state-1",
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        idx = factory.execution.allocate_call_index(
            state.state_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )
        call = factory.execution.record_call(
            state.state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"prompt": "hello"}),
            response_data=RawCallPayload({"text": "world"}),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=_claim_state(factory, state.state_id, member_token=leader_coordination_token(factory, "run-1").membership),
        )

        # Verify it's AVAILABLE first
        result = factory.execution.get_call_response_data(call.call_id)
        assert result.state == CallDataState.AVAILABLE

        # Simulate retention policy purge by deleting the payload file
        import shutil

        shutil.rmtree(tmp_path / "payloads")
        (tmp_path / "payloads").mkdir(mode=0o700)

        result = factory.execution.get_call_response_data(call.call_id)
        assert result.state == CallDataState.PURGED
        assert result.data is None


def test_f10_call_payload_refs_refuse_reclaimed_item() -> None:
    db, factory, state_id = _setup()
    member = leader_coordination_token(factory, "run-1").membership
    item = _claim_state(factory, state_id, member_token=member)
    stored_images: list[StateEngineImage] = []

    class ReclaimedStore(MockPayloadStore):
        def store(self, content: bytes) -> str:
            content_ref = super().store(content)
            with db.write_connection() as conn:
                conn.execute(
                    token_work_items_table.update()
                    .where(token_work_items_table.c.work_item_id == item.work_item_id)
                    .values(attempt=item.attempt + 1)
                )
            stored_images.append(capture_state_engine_image(db, run_id=member.run_id))
            return content_ref

    factory.execution.calls._payload_store = ReclaimedStore()
    with pytest.raises(SchedulerLeaseLostError):
        factory.execution.record_call(
            state_id,
            0,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"request": 1}),
            member_token=member,
            work_item=item,
        )

    assert len(stored_images) == 1
    assert capture_state_engine_image(db, run_id=member.run_id) == stored_images[0]
    with db.read_only_connection() as conn:
        call = conn.execute(select(calls_table)).one()
        assert call.request_hash == stable_hash({"request": 1})
        assert call.request_ref is None
        assert (
            conn.execute(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == member.worker_id)).scalar_one()
            == "active"
        )
