"""PostgreSQL membership, holder and item contention proofs."""

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, select
from tests.fixtures.landscape import expire_leader_seat
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.testcontainer.core.test_coordination_deadline_finalization_postgres import _wait_for_blocker
from tests.unit.core.payload_ledger.test_admission import _RUN
from tests.unit.core.payload_ledger.test_inline import _prepare
from tests.unit.core.payload_ledger.test_member import MemberCases, _claimed_item, _writers

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.errors import RunMembershipLostError
from elspeth.contracts.payload_admission import ClaimRequest
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    payload_attempts_table,
    run_coordination_table,
    run_workers_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.member import for_claim
from elspeth.core.payload_ledger.runtime import RunPayloadPublication

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresMember(MemberCases):
    @pytest.mark.parametrize("lock", ["worker", "item"])
    def test_claim_locks_worker_and_item_before_payload_registration(self, ledger_db: LandscapeDB, tmp_path: Path, lock: str) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(ledger_db, member)
        scoped = for_claim(writer, member_token=member, work_item=item)

        def stage() -> tuple[str, RunPayloadPublication]:
            ref = scoped.store(b"claimed")
            return ref, _prepare(scoped, ref)

        def publish(publication: RunPayloadPublication) -> None:
            with fenced_item_transaction(ledger_db.engine, member_token=member, work_item=item, verb="payload_test") as conn:
                publication.publish_on(conn)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with ledger_db.write_connection() as holder:
                if lock == "worker":
                    locked = select(run_workers_table).where(run_workers_table.c.worker_id == member.worker_id)
                else:
                    locked = select(token_work_items_table).where(token_work_items_table.c.work_item_id == item.work_item_id)
                holder.execute(locked.with_for_update()).one()
                # Staging takes no row lock and writes no ledger row. The registration waits for both rows.
                ref, publication = pool.submit(stage).result(timeout=5)
                registration = pool.submit(publish, publication)
                with pytest.raises(TimeoutError):
                    registration.result(timeout=3)
                with ledger_db.read_only_connection() as conn:
                    assert conn.scalar(select(payload_attempts_table.c.attempt_id)) is None
            registration.result(timeout=15)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(payload_attempts_table.c.state)) == PayloadAttemptState.SEALED
        assert scoped.retrieve(ref) == b"claimed"

    @pytest.mark.parametrize("first", ["the registration", "the sign-off"])
    def test_a_registration_and_the_sign_off_of_its_worker_exclude_each_other(
        self, ledger_db: LandscapeDB, tmp_path: Path, first: str
    ) -> None:
        """The one that comes second waits. Payloads registered before the sign-off stay; none is registered after it."""
        _, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(ledger_db, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        ref = scoped.store(b"claimed")
        publication = _prepare(scoped, ref)
        pids: Queue[int] = Queue()
        second: list[Future[None]] = []

        def register() -> None:
            with fenced_item_transaction(ledger_db.engine, member_token=member, work_item=item, verb="payload_test") as conn:
                publication.publish_on(conn)

        def sign_off() -> None:
            RunCoordinationRepository(ledger_db.engine).depart_worker(member_token=member)

        order = (register, sign_off) if first == "the registration" else (sign_off, register)

        def at_commit(holder: Connection) -> None:
            blocker = holder.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            event.listen(
                ledger_db.engine, "begin", lambda conn: pids.put(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()), once=True
            )
            second.append(pool.submit(order[1]))
            _wait_for_blocker(ledger_db, waiter=pids.get(timeout=5), blocker=blocker)

        with ThreadPoolExecutor(max_workers=1) as pool:
            event.listen(ledger_db.engine, "commit", at_commit, once=True)
            order[0]()
            if first == "the registration":
                second[0].result(timeout=15)
            else:
                with pytest.raises(RunMembershipLostError):
                    second[0].result(timeout=15)
        with ledger_db.read_only_connection() as conn:
            states = conn.scalars(select(payload_attempts_table.c.state)).all()
            assert conn.scalar(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == member.worker_id)) == "departed"
        assert states == ([PayloadAttemptState.SEALED] if first == "the registration" else [])

    def test_takeover_without_binding_waits_for_member_attempt(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, _ = _writers(ledger_db, tmp_path)
        expire_leader_seat(ledger_db, _RUN)
        repo = RunCoordinationRepository(ledger_db.engine)
        pids: Queue[int] = Queue()

        def identify(conn: Connection) -> None:
            pids.put(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

        with ThreadPoolExecutor(max_workers=1) as pool:
            with ledger_db.write_connection() as holder:
                pending = claim_on(
                    holder, writer.binding, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest("b" * 64, True),)
                )
                blocker = holder.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                event.listen(ledger_db.engine, "begin", identify, once=True)
                try:
                    takeover = pool.submit(
                        repo.acquire_run_leadership, run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=80, entry_point="resume"
                    )
                    _wait_for_blocker(ledger_db, waiter=pids.get(timeout=5), blocker=blocker)
                finally:
                    event.remove(ledger_db.engine, "begin", identify)
            with pytest.raises(PayloadLedgerError, match="Pending RUN attempts"):
                takeover.result(timeout=5)
        state = select(payload_attempts_table.c.state).where(payload_attempts_table.c.attempt_id == pending.attempt_id)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(run_coordination_table.c.leader_epoch)) == 1
            assert conn.scalar(state) == PayloadAttemptState.PENDING
        repo.acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=80, entry_point="resume", payload_binding=writer.binding
        )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(run_coordination_table.c.leader_epoch)) == 2
            assert conn.scalar(state) == PayloadAttemptState.INVALIDATED
