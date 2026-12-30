"""Durable call boundaries on both Landscape dialects."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import CallEffect, CallStatus, CallType
from elspeth.contracts.call_data import HTTPCallError, RawCallPayload
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, SchedulerLeaseLostError
from elspeth.contracts.row_data import CallDataState
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import calls_table, run_coordination_table, token_work_items_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run
from tests.fixtures.payload_calls import _REQUEST, _RESPONSE, _RUN, _Run, _run
from tests.unit.core.landscape.test_call_payload_publication import _coverage, _fields
from tests.unit.core.landscape.test_call_recording import _claim_state, _setup


@pytest.fixture
def call_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'calls.db'}"


def begin(run: _Run, *, index: int = 0, prompt: float = 1) -> PendingCall:
    return run.factory.execution.begin_call(
        operation_id=run.operation_id,
        coordination_token=run.token,
        call_index=index,
        call_type=CallType.LLM,
        effect_class=CallEffect.PAID,
        request_data=RawCallPayload({"prompt": prompt}),
    )


class DispatchCases:
    @pytest.mark.parametrize("loss", ["failed", "expired"])
    def test_follower_repeats_the_claim_with_both_call_references(self, call_url, loss):
        from elspeth.contracts.audit import NodeAttempt
        from elspeth.core.landscape import LandscapeDB
        from tests.fixtures.landscape import expire_lease, member_token_for, register_test_worker

        with LandscapeDB.from_url(call_url) as db:
            _, factory, state = _setup(db=db)
            leader = leader_coordination_token(factory, "run-1")
            member = leader.membership
            if loss == "expired":
                register_test_worker(db, run_id="run-1", worker_id="first")
                member = member_token_for(db.engine, worker_id="first", run_id="run-1")
            item = _claim_state(factory, state, member_token=member)
            for index, effect in enumerate((CallEffect.READS, CallEffect.PAID)):
                factory.execution.begin_call(
                    state_id=state,
                    member_token=member,
                    work_item=item,
                    call_type=CallType.HTTP,
                    effect_class=effect,
                    call_index=index,
                    request_data=RawCallPayload({"q": index}),
                )
            opened = factory.query.get_calls(state)
            assert len(opened) == 2
            if loss == "expired":
                expire_lease(db.engine, item.work_item_id)
                assert factory.scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
            else:
                factory.scheduler.mark_failed(member_token=member, work_item_id=item.work_item_id, expected_lease_owner=member.worker_id)
                assert factory.scheduler.leases.requeue_undecided_failed_work(coordination_token=leader) == 1
            register_test_worker(db, run_id="run-1", worker_id="next")
            follower = member_token_for(db.engine, worker_id="next", run_id="run-1")
            claimed = factory.scheduler.claim_ready(member_token=follower, lease_owner="next", lease_seconds=60)
            assert claimed and claimed.attempt == 2

            def visit(attempt):
                return factory.execution.begin_node_state("tok-1", "transform-1", 0, {}, member_token=follower, attempt=attempt)

            repeat = visit(NodeAttempt.begins_claim(1))
            assert json.loads(repeat.context_before_json) == {"repeat_call_ids": [c.call_id for c in opened]}
            assert visit(NodeAttempt(number=2, claim_first=1)).context_before_json is None
            assert factory.query.get_calls(state) == opened

    def test_operation_must_belong_to_the_dispatch_leader_run_before_insert(self, call_url: str) -> None:
        from elspeth.core.landscape import LandscapeDB

        with LandscapeDB.from_url(call_url) as db:
            current = make_recorder_with_run(db=db)
            other = make_recorder_with_run(db=db)
            execution = RecorderFactory(db).execution
            own = execution.begin_operation(current.source_node_id, "source_load", coordination_token=current.coordination_token)
            foreign = execution.begin_operation(other.source_node_id, "source_load", coordination_token=other.coordination_token)
            inserts = []

            @event.listens_for(db.engine, "before_cursor_execute")
            def record(conn, cursor, statement, parameters, context, many):
                if statement.startswith("INSERT INTO calls "):
                    inserts.append(statement)

            def dispatch(operation_id: str) -> PendingCall:
                return execution.begin_call(
                    operation_id=operation_id,
                    coordination_token=current.coordination_token,
                    call_index=0,
                    call_type=CallType.LLM,
                    effect_class=CallEffect.PAID,
                    request_data=RawCallPayload({"prompt": 1}),
                )

            with pytest.raises(AuditIntegrityError, match="call parent operation does not belong to the authorized run"):
                dispatch(foreign.operation_id)
            assert inserts == []
            assert not execution.get_operation_calls(foreign.operation_id)
            dispatch(own.operation_id)
            assert len(inserts) == 1
            (opened,) = execution.get_operation_calls(own.operation_id)
            assert opened.status is CallStatus.SENT

    def test_separate_publications_and_journal(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path) as run:
            mutations = []

            @event.listens_for(run.db.engine, "after_cursor_execute")
            def record(conn, cursor, statement, parameters, context, many):
                if statement.startswith(("INSERT INTO calls ", "UPDATE calls ")):
                    mutations.append(statement.split()[0])

            pending = begin(run)
            require_no_active_transaction(run.db.engine)
            [opened] = run.factory.execution.get_operation_calls(run.operation_id)
            assert opened.status.value == "sent" and opened.settled_at is None and opened.effect_class.value == "paid"
            assert opened.response_hash is opened.response_ref is opened.error_json is None
            assert opened.request_ref == sha256(_REQUEST).hexdigest()
            assert run.store.retrieve(opened.request_ref) == _REQUEST
            assert run.factory.execution.get_call_request_data(opened.call_id).data == {"prompt": 1}
            assert run.factory.execution.get_call_response_data(opened.call_id).state is CallDataState.NEVER_STORED
            assert run.factory.execution.get_all_operation_calls_for_run(_RUN) == [opened]
            assert run.factory.execution.get_all_calls_for_run(_RUN) == [opened]
            assert _coverage(run.db) == _fields(opened.call_id, request_ref=opened.request_ref)
            assert mutations == ["INSERT"]
            result = pending.settle(status=CallStatus.SUCCESS, response_data=RawCallPayload({"answer": 2}))
            assert mutations == ["INSERT", "UPDATE"]
            [done] = run.factory.execution.get_operation_calls(run.operation_id)
            assert done.call_id == opened.call_id == result.call_id
            assert done.status == CallStatus.SUCCESS and done.settled_at is not None
            assert done.response_ref == sha256(_RESPONSE).hexdigest()
            assert run.store.retrieve(done.response_ref) == _RESPONSE
            assert _coverage(run.db) == _fields(done.call_id, request_ref=opened.request_ref, response_ref=done.response_ref)
            journal = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
            assert [row["request_payload"] for row in journal if row.get("request_ref") == opened.request_ref] == [_REQUEST.decode()]
            assert [row["response_payload"] for row in journal if row.get("response_ref") == done.response_ref] == [_RESPONSE.decode()]
            with pytest.raises(AuditIntegrityError):
                pending.settle(status=CallStatus.ERROR)
            assert run.factory.execution.get_operation_calls(run.operation_id) == [done]

    def test_begin_refuses_transaction(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path) as run:
            with run.db.write_connection(), pytest.raises(NestedAcquisitionError):
                begin(run)
            assert not run.factory.execution.get_operation_calls(run.operation_id)

    def test_settle_requires_own_transaction(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path) as run:
            pending = begin(run)
            with run.db.write_connection(), pytest.raises(NestedAcquisitionError):
                pending.settle(status=CallStatus.SUCCESS)
            assert run.factory.execution.get_operation_calls(run.operation_id)[0].status is CallStatus.SENT

    @pytest.mark.parametrize("kind", [CallType.HTTP, CallType.HTTP_REDIRECT])
    def test_http_requires_class(self, call_url: str, tmp_path: Path, kind: CallType):
        with _run(call_url, tmp_path) as run, pytest.raises(ValueError, match="effect_class"):
            run.factory.execution.record_operation_call(
                operation_id=run.operation_id,
                coordination_token=run.token,
                call_type=kind,
                status=CallStatus.SUCCESS,
                request_data=RawCallPayload({}),
            )

    def test_response_file_error_keeps_outcome(self, call_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        with _run(call_url, tmp_path) as run:
            pending = begin(run)

            def fail(*args, **kwargs):
                raise OSError("storage unavailable")

            monkeypatch.setattr(files, "install", fail)
            with pytest.raises(LandscapePostCommitError):
                pending.settle(status=CallStatus.SUCCESS, response_data=RawCallPayload({"answer": 2}))
            [call] = run.factory.execution.get_operation_calls(run.operation_id)
            assert call.status is CallStatus.SUCCESS and call.settled_at is not None
            assert call.response_ref is None and call.response_hash == sha256(_RESPONSE).hexdigest()
            assert call.request_ref == sha256(_REQUEST).hexdigest()

    def test_refused_request_is_terminal(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path) as run:
            with pytest.raises(InvalidCallRequest) as refused:
                begin(run, prompt=float("nan"))
            [call] = run.factory.execution.get_operation_calls(run.operation_id)
            assert call.call_id == refused.value.call_id and call.status is CallStatus.ERROR
            assert call.settled_at is not None and json.loads(call.error_json)["request_sent"] is False
            begin(run, index=1).settle(status=CallStatus.SUCCESS, response_data=RawCallPayload({"answer": 2}))

    def test_single_insert_for_local_results(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path) as run:
            writes = []

            @event.listens_for(run.db.engine, "after_cursor_execute")
            def record(conn, cursor, statement, parameters, context, many):
                if statement.startswith(("INSERT INTO calls ", "UPDATE calls ")):
                    writes.append(statement.split()[0])

            execution = run.factory.execution
            for index, error in enumerate((HTTPCallError.invalid_header(), HTTPCallError.interrupted_before_send())):
                call = execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.ERROR,
                    RawCallPayload({"url": "https://example.org/"}),
                    effect_class=CallEffect.READS,
                    error=error,
                    coordination_token=run.token,
                    limiter_wait_ms=float(index),
                    call_index=index,
                )
                assert call.request_ref == call.request_hash and call.settled_at
            with pytest.raises(InvalidCallRequest):
                begin(run, index=2, prompt=float("inf"))
            assert writes == ["INSERT"] * 3

    def test_request_install_precedes_dispatch(self, call_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        with _run(call_url, tmp_path) as run:

            def fail(*args, **kwargs):
                require_no_active_transaction(run.db.engine)
                raise OSError("unavailable")

            monkeypatch.setattr(files, "install", fail)
            with pytest.raises(LandscapeRecordError):
                begin(run)
            assert not run.factory.execution.get_operation_calls(run.operation_id)

    def test_overlapping_allocations_and_settlement(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path, journal=False) as run:
            first = run.factory.execution
            other = RecorderFactory(run.db, payload_store=run.store).execution
            proposed = [e.allocate_operation_call_index(run.operation_id, coordination_token=run.token) for e in (first, other)]
            assert proposed == [0, 0]
            one = begin(run, index=proposed[0])
            two = other.begin_call(
                operation_id=run.operation_id,
                coordination_token=run.token,
                call_index=proposed[1],
                call_type=CallType.LLM,
                effect_class=CallEffect.PAID,
                request_data=RawCallPayload({"prompt": 2}),
            )
            second = two.settle(status=CallStatus.SUCCESS)
            assert second.call_index == 1
            race = Barrier(2)

            def settle(status):
                race.wait()
                try:
                    return one.settle(status=status).status
                except AuditIntegrityError:
                    return None

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(settle, (CallStatus.ERROR, CallStatus.SUCCESS)))
            a, b = first.get_operation_calls(run.operation_id)
            assert results.count(None) == 1 and a.status in results and a.call_index == 0
            assert b.call_id == second.call_id and b.status is CallStatus.SUCCESS and b.call_index == 1

    def test_leader_loss_limits_completion_to_own_call(self, call_url: str, tmp_path: Path):
        with _run(call_url, tmp_path, journal=False) as run:
            first = begin(run)
            begin(run, index=1)
            with run.db.write_connection() as conn:
                conn.execute(
                    run_coordination_table.update()
                    .where(run_coordination_table.c.run_id == _RUN)
                    .values(leader_epoch=run.token.leader_epoch + 1)
                )
            first.settle(status=CallStatus.SUCCESS, response_data=RawCallPayload({"answer": 2}))
            with pytest.raises(RunLeadershipLostError):
                begin(run, index=2)
            done, other = run.factory.execution.get_operation_calls(run.operation_id)
            assert done.status is CallStatus.SUCCESS and done.response_hash == sha256(_RESPONSE).hexdigest()
            assert other.status.value == "sent"

    @pytest.mark.parametrize("invalid", [{"status": "success"}, {"effect_class": "other"}, {"prompt_tokens": 1}, {"status": "other"}])
    def test_open_invariants(self, call_url: str, tmp_path: Path, invalid):
        with _run(call_url, tmp_path) as run:
            begin(run)
            with pytest.raises(IntegrityError), run.db.write_connection() as conn:
                conn.execute(calls_table.update().values(**invalid))


class TestSQLiteDispatch(DispatchCases):
    pass


def test_interleaved_pairs_follow_allocation_order():
    db, factory, state = _setup()
    with closing(db):
        member = leader_coordination_token(factory, "run-1").membership
        item = _claim_state(factory, state, member_token=member)
        writer = factory.plugin_audit_writer()

        def send(kind: CallType) -> int:
            index = writer.allocate_call_index(state, member_token=member, work_item=item)
            pending = writer.begin_call(
                state_id=state,
                call_index=index,
                call_type=kind,
                effect_class=CallEffect.PAID,
                request_data=RawCallPayload({"index": index}),
                member_token=member,
                work_item=item,
            )
            return pending.settle(status=CallStatus.SUCCESS).call_index

        assert send(CallType.HTTP) == 0
        assert send(CallType.LLM) == 1
        assert [call.call_index for call in factory.query.get_calls(state)] == [0, 1]
        assert [send(kind) for kind in [CallType.HTTP, CallType.LLM] * 3] == [2, 3, 4, 5, 6, 7]
        assert [call.call_index for call in factory.query.get_calls(state)] == list(range(8))


def test_rotated_claim_may_only_complete_its_call():
    db, factory, state = _setup()
    with closing(db):
        member = leader_coordination_token(factory, "run-1").membership
        item = _claim_state(factory, state, member_token=member)

        def send(index):
            return factory.execution.begin_call(
                state_id=state,
                member_token=member,
                work_item=item,
                call_type=CallType.HTTP,
                effect_class=CallEffect.READS,
                call_index=index,
                request_data=RawCallPayload({"prompt": 1}),
            )

        first = send(0)
        [opened] = factory.query.get_calls(state)
        assert opened.status is CallStatus.SENT
        assert factory.query.get_calls_for_states([state]) == [opened]
        assert factory.query.get_all_calls_for_run("run-1") == [opened]
        assert factory.execution.find_call_by_request_hash("run-1", CallType.HTTP, sha256(_REQUEST).hexdigest()) is None
        with db.write_connection() as conn:
            conn.execute(
                token_work_items_table.update()
                .where(token_work_items_table.c.work_item_id == item.work_item_id)
                .values(status="terminal", lease_owner=None)
            )
        first.settle(status=CallStatus.SUCCESS, response_data=RawCallPayload({"answer": 2}))
        with pytest.raises(SchedulerLeaseLostError):
            send(1)
        with db.read_only_connection() as conn:
            assert conn.scalars(select(calls_table.c.status)).all() == ["success"]
