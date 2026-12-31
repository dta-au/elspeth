"""PostgreSQL membership, registration and item contention proofs."""

from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from queue import Queue

import pytest
from sqlalchemy import Connection, event, select
from tests.fixtures import payload_postgres
from tests.fixtures.payload_members import _claimed_item, _writers
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.fixtures.run_payload_admission import _RUN
from tests.helpers.payload_writes import owner_uses
from tests.testcontainer.core.test_coordination_deadline_finalization_postgres import _wait_for_blocker
from tests.unit.core.payload_ledger.test_member import MemberCases

from elspeth.contracts.errors import RunMembershipLostError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    payload_uses_table,
    run_workers_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.member import for_claim

ledger_db = payload_postgres.ledger_db
pytestmark = pytest.mark.testcontainer


class TestPostgresMember(MemberCases):
    @pytest.mark.parametrize("lock", ["worker", "item"])
    def test_claim_locks_worker_and_item_before_payload_registration(self, ledger_db: LandscapeDB, tmp_path: Path, lock: str) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(leader, member)
        scoped = for_claim(writer, member_token=member, work_item=item)

        ref = sha256(b"claimed").hexdigest()
        before = owner_uses(ledger_db, "RUN", _RUN)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with ledger_db.write_connection() as holder:
                if lock == "worker":
                    locked = select(run_workers_table).where(run_workers_table.c.worker_id == member.worker_id)
                else:
                    locked = select(token_work_items_table).where(token_work_items_table.c.work_item_id == item.work_item_id)
                holder.execute(locked.with_for_update()).one()
                registration = pool.submit(scoped.store, b"claimed")
                with pytest.raises(TimeoutError):
                    registration.result(timeout=3)
                assert owner_uses(ledger_db, "RUN", _RUN) == before
            assert registration.result(timeout=15) == ref
        assert owner_uses(ledger_db, "RUN", _RUN) == before | {(writer.binding.namespace, "RUN", _RUN, "CONTENT", "", ref)}
        assert scoped.retrieve(ref) == b"claimed"

    @pytest.mark.parametrize("first", ["the registration", "the sign-off"])
    def test_a_registration_and_the_sign_off_of_its_worker_exclude_each_other(
        self, ledger_db: LandscapeDB, tmp_path: Path, first: str
    ) -> None:
        """The one that comes second waits. Payloads registered before the sign-off stay; none is registered after it."""
        leader, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(leader, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        ref = sha256(b"claimed").hexdigest()
        scoped.verify((ref,), content={ref: b"claimed"})
        pids: Queue[int] = Queue()
        second: list[Future[None]] = []

        def register() -> None:
            scoped._ledger.register(scoped._facts((ref,), ()))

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
            states = conn.scalars(select(payload_uses_table.c.digest).where(payload_uses_table.c.digest == ref)).all()
            assert conn.scalar(select(run_workers_table.c.status).where(run_workers_table.c.worker_id == member.worker_id)) == "departed"
        assert states == ([ref] if first == "the registration" else [])
