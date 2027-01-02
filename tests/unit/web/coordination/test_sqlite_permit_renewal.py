"""Lease renewal beside continuous run permissions in one SQLite process."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from uuid import UUID

import pytest
from sqlalchemy import event
from tests.fixtures.identities import ensure_test_identity

from elspeth.contracts.limiter_wait import renew_claim_during_limiter_waits
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.rate_limit_authority import RepositoryRateLimitAuthority
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema


@pytest.mark.timing_sensitive
def test_continuous_permissions_leave_room_for_real_renewals(tmp_path):
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        owner = SQLiteLocalSessionOperationAuthority(engine)
        made = owner.create_session_with_initial_fence(
            user_id="alice", title="t", auth_provider_type="local", owner_instance_id="a", lease_seconds=60
        )
        context = owner.acquire(
            session_id=UUID(str(made.id)), operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="a", lease_seconds=60
        )
        writers = [RepositoryRateLimitAuthority(engine, signing_key=b"m" * 32) for _ in range(2)]
        barrier = threading.Barrier(9, timeout=120)
        main = threading.current_thread()
        first = threading.Event()
        transactions = []

        @event.listens_for(engine, "begin")
        def started(conn):
            if threading.current_thread() is not main:
                transactions.append(time.monotonic())
                first.set()

        def ask(index):
            barrier.wait()
            for _ in range(80):
                assert writers[index % 2].admit_run_call(str(index % 3), 60000).allowed

        renewals = []
        with ThreadPoolExecutor(8) as workers:
            jobs = [workers.submit(ask, index) for index in range(8)]
            barrier.wait()
            assert first.wait(120)
            while any(not job.done() for job in jobs):
                start = time.monotonic()
                context = owner.renew(context, lease_seconds=60)
                renewals.append(time.monotonic() - start)
                wait(jobs, timeout=0.2)
            for job in jobs:
                job.result()
        assert renewals
        assert len(transactions) == 640
        assert all(end - start >= 1 for start, end in zip(transactions, transactions[25:], strict=False))
        owner.release(context)
    finally:
        engine.dispose()


def test_stop_while_another_permit_owns_the_turn(tmp_path):
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        authority = RepositoryRateLimitAuthority(engine, signing_key=b"m" * 32)
        inside, release, waiting = (threading.Event() for _ in range(3))
        stop = _ObservedStop(waiting)

        @event.listens_for(engine, "commit")
        def held(conn):
            inside.set()
            assert release.wait(120)

        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(authority.admit_run_call, "one", 1)
            try:
                assert inside.wait(120)
                second = workers.submit(authority.admit_run_call, "two", 1, stop=stop)
                assert waiting.wait(120)
                stop.set()
                with pytest.raises(InterruptedError):
                    second.result(120)
            finally:
                release.set()
            assert first.result().allowed
    finally:
        engine.dispose()


class _ObservedStop(threading.Event):
    def __init__(self, waiting):
        super().__init__()
        self.waiting = waiting

    def is_set(self):
        self.waiting.set()
        return super().is_set()


def test_sqlite_turns_renew_the_waiting_row_and_pass_a_cancelled_ticket(tmp_path):
    from tests.integration.engine.test_follower_retry_and_reclaim import _begin_run, _RenderTransform

    run = _begin_run(tmp_path, lambda *_: [_RenderTransform(input_connection="inbound", on_success="output")])
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        scheduler = run.factory.scheduler
        member = run.leader.membership
        claimed = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=300)
        assert claimed is not None and claimed.lease_expires_at is not None
        initialize_session_schema(engine)
        writers = [RepositoryRateLimitAuthority(engine, signing_key=b"m" * 32) for _ in range(2)]
        inside, release, renewed = (threading.Event() for _ in range(3))
        arrivals = [threading.Event() for _ in range(9)]
        stops = [_ObservedStop(arrival) for arrival in arrivals]
        caller = threading.local()
        order = []
        renewals = []

        @event.listens_for(engine, "begin")
        def started(conn):
            order.append(caller.index)
            if caller.index == 0:
                inside.set()
                assert release.wait(120)

        def renew():
            assert caller.index == 5
            deadline = scheduler.heartbeat_lease(
                member_token=member, work_item_id=claimed.work_item_id, lease_owner=member.worker_id, lease_seconds=600
            )
            renewals.append(deadline)
            if len(renewals) == 2:
                renewed.set()

        def ask(index):
            caller.index = index
            with renew_claim_during_limiter_waits(renew if index == 5 else None):
                return writers[index % 2].admit_run_call("other" if index == 5 else "busy", 100, stop=stops[index])

        with ThreadPoolExecutor(len(stops)) as workers:
            jobs = [workers.submit(ask, 0)]
            try:
                assert inside.wait(120)
                for index in range(1, len(stops)):
                    jobs.append(workers.submit(ask, index))
                    assert arrivals[index].wait(120)
                stops[3].set()
                with pytest.raises(InterruptedError):
                    jobs[3].result(120)
                assert renewed.wait(30)
                assert order == [0]
                assert run.reload()[run.token_id].lease_expires_at > claimed.lease_expires_at
            finally:
                release.set()
            for index, job in enumerate(jobs):
                if index != 3:
                    assert job.result().allowed
        assert order == [0, 1, 2, 4, 5, 6, 7, 8]
    finally:
        run.db.close()
        engine.dispose()


def test_only_a_started_sqlite_transaction_charges_spacing(tmp_path, monkeypatch):
    from elspeth.web.coordination import rate_limit_authority

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        writer = RepositoryRateLimitAuthority(engine, signing_key=b"m" * 32)
        monkeypatch.setattr(rate_limit_authority, "_sqlite_ready_at", 0.0)
        stop = threading.Event()
        stop.set()
        with pytest.raises(InterruptedError):
            writer.admit_run_call("cancelled", 1, stop=stop)
        assert rate_limit_authority._sqlite_ready_at == 0.0

        @event.listens_for(engine, "checkout", once=True)
        def refuse_checkout(*args):
            raise RuntimeError("checkout refused")

        with pytest.raises(RuntimeError, match="checkout refused"):
            writer.admit_run_call("unstarted", 1)
        assert rate_limit_authority._sqlite_ready_at == 0.0
        assert writer.admit_run_call("started", 1).allowed
        assert rate_limit_authority._sqlite_ready_at > 0
    finally:
        engine.dispose()
