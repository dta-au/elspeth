"""Follower payload authority on actual member and item transactions."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.errors import JoinRefusedError, SchedulerLeaseLostError
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_member_transaction
from elspeth.core.landscape.schema import (
    run_coordination_table,
    run_workers_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.member import for_claim, for_member, member_payload_store
from elspeth.core.payload_ledger.row_references import settle_on
from tests.fixtures.landscape import expire_leader_seat, expire_lease
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.payload_members import _claimed_item, _writers
from tests.fixtures.run_payload_admission import _PERMIT, _RUN, promoted, staged
from tests.helpers.payload_writes import owner_uses


class MemberCases:
    def test_runnable_join_requires_a_payload_binding(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        repo = RunCoordinationRepository(ledger_db.engine)
        with pytest.raises(JoinRefusedError):
            repo.admit_follower(run_id=_RUN, worker_id=mint_worker_id(_RUN), config_hash=stable_hash({}), window_seconds=300)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(run_workers_table.c.worker_id)).all() == [leader.worker_id]

    @pytest.mark.parametrize("fault", ["foreign_root", "prepared"])
    def test_refused_binding_leaves_no_worker(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        permit = _PERMIT if fault == "prepared" else None
        context = staged(ledger_db, tmp_path, permit=permit)
        leader = promoted(context, permit=permit)
        binding = context.store.binding
        if fault == "foreign_root":
            binding = replace(binding, root_id="a" * 32)
        with pytest.raises(JoinRefusedError):
            RunCoordinationRepository(ledger_db.engine).admit_follower(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                config_hash=stable_hash({}),
                window_seconds=300,
                payload_binding=binding,
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(run_workers_table.c.worker_id)).all() == [leader.worker_id]

    def test_member_writes_do_not_renew_or_mint_leadership(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        assert writer.authority.token is None
        assert writer.authority.member_token == member
        with pytest.raises(PayloadAuthorityError):
            for_member(leader, member_token=member)
        assert leader.authority.token is not None
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(select(run_coordination_table)).one()
        ref = writer.store(b"follower")
        assert writer.retrieve(ref) == b"follower"
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            writer.require_read_authority_on(conn)
        assert owner_uses(ledger_db, "RUN", _RUN) == {(writer.binding.namespace, "RUN", _RUN, "CONTENT", "", ref)}
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(run_coordination_table)).one() == before
        with pytest.raises(PayloadAuthorityError):
            writer.for_operation("leader-only")
        derived = for_member(leader, member_token=leader.authority.token.membership)
        assert derived.authority.token is None
        assert derived.retrieve(derived.store(b"member")) == b"member"

    def test_member_cannot_bind_to_a_different_store(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        with pytest.raises(PayloadLedgerError):
            member_payload_store(ledger_db, binding=replace(writer.binding, root_id="a" * 32), member_token=member)

    def test_existing_member_must_rebind_after_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        ref = writer.store(b"prior epoch")
        expire_leader_seat(ledger_db, _RUN)
        successor = RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=80, entry_point="resume", payload_binding=writer.binding
        )
        with pytest.raises(PayloadAuthorityError):
            writer.store(b"stale")
        with pytest.raises(PayloadLedgerError):
            writer.retrieve(ref)
        with (
            fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn,
            pytest.raises(PayloadAuthorityError),
        ):
            writer.require_read_authority_on(conn)
        current = member_payload_store(ledger_db, binding=writer.binding, member_token=member)
        assert current.authority.token is None
        assert current.authority.seat_epoch == successor.leader_epoch
        assert current.retrieve(ref) == b"prior epoch"

    def test_departure_refuses_reads_writes_and_publication(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        ref = writer.store(b"held")
        RunCoordinationRepository(ledger_db.engine).depart_worker(member_token=member)
        with pytest.raises(PayloadLedgerError):
            writer.retrieve(ref)
        with pytest.raises(PayloadAuthorityError):
            writer.store(b"later")
        with ledger_db.write_connection() as conn, pytest.raises(PayloadAuthorityError):
            settle_on(conn, writer, {}, prior=False)

    def test_item_rotation_ends_held_authority_while_lease_expiry_alone_does_not(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(leader, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        key = scoped.store(b"claimed")
        expire_lease(ledger_db.engine, item.work_item_id)
        assert scoped.retrieve(key) == b"claimed"
        with fenced_item_transaction(ledger_db.engine, member_token=member, work_item=item, verb="payload_test") as conn:
            scoped.require_read_authority_on(conn)
        before = owner_uses(ledger_db, "RUN", _RUN)
        with ledger_db.write_connection() as conn:
            conn.execute(token_work_items_table.update().values(attempt=2))
        with pytest.raises(SchedulerLeaseLostError):
            scoped.verify((key,))
        with pytest.raises(PayloadAuthorityError):
            scoped.store(b"other")
        with pytest.raises(PayloadAuthorityError):
            scoped.retrieve(key)
        with ledger_db.write_connection() as conn, pytest.raises(PayloadAuthorityError):
            settle_on(conn, scoped, {}, prior=False)
        assert owner_uses(ledger_db, "RUN", _RUN) == before
        with pytest.raises(PayloadAuthorityError):
            for_claim(writer, member_token=member, work_item=replace(item, lease_owner="other"))

    def test_item_proof_cannot_be_rebound(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(leader, member)
        before = owner_uses(ledger_db, "RUN", _RUN)
        for changed in (replace(item, work_item_id="other"), replace(item, token_id="other"), replace(item, row_id="other")):
            scoped = for_claim(writer, member_token=member, work_item=changed)
            with pytest.raises(SchedulerLeaseLostError):
                scoped.verify(())
            with pytest.raises(PayloadAuthorityError):
                scoped.store(b"must not stage")
            with pytest.raises(PayloadAuthorityError):
                for_member(scoped, member_token=member)
        assert owner_uses(ledger_db, "RUN", _RUN) == before


class TestSQLiteMember(MemberCases):
    pass
