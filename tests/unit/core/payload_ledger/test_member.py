"""Follower payload authority on actual member and item transactions."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import WorkerMembershipToken, mint_worker_id
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import JoinRefusedError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError, PayloadLedgerError, PayloadPublicationError
from elspeth.contracts.scheduler import TokenWorkItem, TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_member_transaction
from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.schema import (
    payload_attempts_table,
    payload_publications_table,
    rows_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.member import for_claim, for_member, member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import expire_leader_seat, make_factory, register_test_node
from tests.unit.core.payload_ledger import test_runtime as runtime_cases
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

ledger_db = runtime_cases.ledger_db


def _writers(db: LandscapeDB, tmp_path: Path) -> tuple[RunPayloadStore, RunPayloadStore, WorkerMembershipToken]:
    context = staged(db, tmp_path)
    token = promoted(context)
    leader = context.activate(token=token)
    member = RunCoordinationRepository(db.engine).admit_follower(
        run_id=_RUN, worker_id=mint_worker_id(_RUN), config_hash="a" * 64, window_seconds=300, payload_binding=leader.binding
    )
    return leader, member_payload_store(db, binding=leader.binding, member_token=member), member


def _claimed_item(db: LandscapeDB, member: WorkerMembershipToken) -> TokenWorkItem:
    """A real persisted claim, independent of the scheduler's own payload wiring."""
    register_test_node(make_factory(db).data_flow, _RUN, "source", node_type=NodeType.SOURCE, plugin_name="source")
    with db.write_connection() as conn:
        now = read_landscape_decision_time(conn)
        conn.execute(
            rows_table.insert().values(
                run_id=_RUN,
                row_id="row",
                source_node_id="source",
                source_row_index=0,
                ingest_sequence=0,
                source_data_hash="0" * 64,
                created_at=now,
            )
        )
        conn.execute(tokens_table.insert().values(run_id=_RUN, row_id="row", token_id="token", created_at=now))
        row = (
            conn.execute(
                token_work_items_table.insert()
                .values(
                    work_item_id="item",
                    run_id=_RUN,
                    row_id="row",
                    token_id="token",
                    step_index=0,
                    ingest_sequence=0,
                    row_payload_json="{}",
                    status=TokenWorkStatus.LEASED,
                    attempt=1,
                    lease_owner=member.worker_id,
                    lease_expires_at=now,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                    lineage_path_json="[]",
                )
                .returning(token_work_items_table)
            )
            .mappings()
            .one()
        )
    return item_from_mapping(row)


class MemberCases:
    def test_runnable_join_requires_a_payload_binding(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        repo = RunCoordinationRepository(ledger_db.engine)
        with pytest.raises(JoinRefusedError):
            repo.admit_follower(run_id=_RUN, worker_id=mint_worker_id(_RUN), config_hash="a" * 64, window_seconds=300)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalars(select(run_workers_table.c.worker_id)).all() == [leader.worker_id]

    @pytest.mark.parametrize("fault", ["foreign_root", "prepared", "marked"])
    def test_refused_binding_leaves_no_worker(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        permit = _PERMIT if fault == "prepared" else None
        context = staged(ledger_db, tmp_path, permit=permit)
        leader = promoted(context, permit=permit)
        binding = context.store.binding
        if fault == "foreign_root":
            binding = replace(binding, root_id="a" * 32)
        if fault == "marked":
            with ledger_db.write_connection() as conn:
                conn.execute(runs_table.update().values(payloads_purged_at=read_landscape_decision_time(conn)))
        with pytest.raises(JoinRefusedError):
            RunCoordinationRepository(ledger_db.engine).admit_follower(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                config_hash="a" * 64,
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
        receipt = writer.prepare(
            (PayloadAssociation("response", ref, False),), operation_id="op", publication_id="pub", owner_table="calls", owner_key="call"
        )
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            receipt.validate_on(conn)
            assert receipt.publish_on(conn) == receipt.receipt
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(run_coordination_table)).one() == before
            assert conn.execute(select(payload_attempts_table.c.worker_id, payload_attempts_table.c.seat_epoch)).one() == (
                member.worker_id,
                1,
            )
        with pytest.raises(PayloadAuthorityError):
            writer.for_operation("leader-only")
        derived = for_member(leader, member_token=leader.authority.token.membership)
        assert derived.authority.token is None
        assert derived.retrieve(derived.store(b"member")) == b"member"

    def test_member_revalidates_exact_seals_on_retry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        ref = writer.store(b"follower")
        publication = writer.prepare(
            (PayloadAssociation("response", ref, False),), operation_id="op", publication_id="pub", owner_table="calls", owner_key="call"
        )
        substitute = writer.adopt(ref)
        assert publication.seals != (substitute,)
        swapped = replace(publication, seals=(substitute,))
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            publication.validate_on(conn)
            with pytest.raises(PayloadPublicationError):
                swapped.validate_on(conn)
            with pytest.raises(PayloadPublicationError):
                swapped.publish_on(conn)
            key = payload_publications_table.c.publication_id
            assert conn.scalar(select(key).where(key == "pub")) is None
            assert publication.publish_on(conn) == publication.receipt

    def test_existing_member_must_rebind_after_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        ref = writer.store(b"prior epoch")
        publication = writer.prepare(
            (PayloadAssociation("response", ref, False),), operation_id="op", publication_id="pub", owner_table="calls", owner_key="call"
        )
        # Only a published payload outlives its writer's epoch: publication is what registers it.
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            publication.publish_on(conn)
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
            publication.publish_on(conn)
        current = member_payload_store(ledger_db, binding=writer.binding, member_token=member)
        assert current.authority.token is None
        assert current.authority.seat_epoch == successor.leader_epoch
        current.adopt(ref)
        assert current.retrieve(ref) == b"prior epoch"

    def test_departure_refuses_reads_writes_and_publication(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        ref = writer.store(b"held")
        receipt = writer.prepare((), operation_id="op", publication_id="pub", owner_table="calls", owner_key="call")
        RunCoordinationRepository(ledger_db.engine).depart_worker(member_token=member)
        with pytest.raises(PayloadLedgerError):
            writer.retrieve(ref)
        with pytest.raises(RunMembershipLostError):
            writer.store(b"later")
        with ledger_db.write_connection() as conn, pytest.raises(PayloadAuthorityError):
            receipt.publish_on(conn)

    def test_item_rotation_ends_held_authority_while_lease_expiry_alone_does_not(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(ledger_db, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        key = scoped.store(b"claimed")
        fields = (PayloadAssociation("request", key, False),)
        publication = scoped.prepare(fields, operation_id="o", publication_id="p", owner_table="calls", owner_key="call")
        with fenced_item_transaction(ledger_db.engine, member_token=member, work_item=item, verb="payload_test") as conn:
            publication.validate_on(conn)
            publication.publish_on(conn)
        with ledger_db.write_connection() as conn:
            conn.execute(token_work_items_table.update().values(attempt=2))
        with pytest.raises(SchedulerLeaseLostError):
            scoped.store(b"other")
        with pytest.raises(PayloadLedgerError):
            scoped.retrieve(key)
        with ledger_db.write_connection() as conn:
            with pytest.raises(SchedulerLeaseLostError):
                publication.validate_on(conn)
            with pytest.raises(SchedulerLeaseLostError):
                publication.publish_on(conn)
        with pytest.raises(PayloadAuthorityError):
            for_claim(writer, member_token=member, work_item=replace(item, lease_owner="other"))

    def test_item_proof_cannot_be_rebound(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(ledger_db, member)
        for changed in (replace(item, work_item_id="other"), replace(item, token_id="other"), replace(item, row_id="other")):
            scoped = for_claim(writer, member_token=member, work_item=changed)
            with pytest.raises(SchedulerLeaseLostError):
                scoped.store(b"must not stage")
            with pytest.raises(PayloadAuthorityError):
                for_member(scoped, member_token=member)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(payload_attempts_table.c.attempt_id)) is None


class TestSQLiteMember(MemberCases):
    pass
