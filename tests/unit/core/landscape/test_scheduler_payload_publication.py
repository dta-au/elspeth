"""A scheduler cursor carries one exact published envelope through retries and restarts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, NodeType
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthorityError,
    PayloadPublicationError,
    PayloadUnregisteredError,
)
from elspeth.contracts.scheduler import BarrierEmission, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler.payloads import SchedulerPayloads
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    PayloadAuditEventKind,
    payload_associations_table,
    payload_attempts_table,
    payload_audit_events_table,
    payload_digests_table,
    payload_obligations_table,
    payload_publications_table,
    run_coordination_events_table,
    run_workers_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy
from elspeth.core.payload_ledger.row_references import require_dependency_roles_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import expire_leader_seat, make_factory, member_token_for
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

_BLOB = b"scheduler dependency"
_REF = sha256(_BLOB).hexdigest()
_ROLE = '["scalar","read","blob_ref",null]'


@dataclass(frozen=True)
class _Run:
    store: RunPayloadStore
    scheduler: TokenSchedulerRepository
    leader: CoordinationToken
    member: WorkerMembershipToken

    def cold_scheduler(self) -> TokenSchedulerRepository:
        fresh = RunPayloadStore.resume(self.store.db, binding=self.store.binding, token=self.leader, dependencies=self.store.dependencies)
        return make_factory(self.store.db, payload_store=fresh).scheduler


@pytest.fixture
def run(tmp_path: Path) -> Iterator[_Run]:
    with scheduler_run(f"sqlite:///{tmp_path / 'scheduler.db'}", tmp_path) as case:
        yield case


@contextmanager
def scheduler_run(url: str, tmp_path: Path) -> Iterator[_Run]:
    with LandscapeDB.from_url(url) as db:
        graph = ExecutionGraph()
        nodes = (
            ("source", NodeType.SOURCE, "csv"),
            ("plain", NodeType.TRANSFORM, "identity"),
            ("batch", NodeType.AGGREGATION, "identity"),
            ("plain-batch", NodeType.AGGREGATION, "identity"),
            ("read", NodeType.TRANSFORM, "blob_text_expand"),
            ("sink", NodeType.SINK, "json"),
        )
        for name, kind, plugin in nodes:
            graph.add_node(name, node_type=kind, plugin_name=plugin)
        graph.add_edge("source", "plain", label="continue")
        graph.add_edge("batch", "read", label="continue")
        stage = staged(db, tmp_path)
        leader = promoted(stage)
        store = stage.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
        factory = make_factory(db, payload_store=store)
        for name, kind, plugin in nodes:
            factory.data_flow.register_node(
                plugin,
                kind,
                "1.0",
                {},
                node_id=name,
                determinism=Determinism.DETERMINISTIC,
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=leader,
            )
        for index in (0, 1):
            factory.data_flow.create_row_with_token(
                "source",
                index,
                {"index": index},
                row_id=f"row-{index}",
                token_id=f"token-{index}",
                source_row_index=index,
                ingest_sequence=index,
                coordination_token=leader,
            )
        # Use a different handle. The scheduler must acquire its own coverage.
        writer = RunPayloadStore.resume(db, binding=store.binding, token=leader)
        assert writer.store(_BLOB) == _REF
        yield _Run(store, factory.scheduler, leader, member_token_for(db.engine, worker_id=leader.worker_id))


def _payload(ref: str = _REF) -> str:
    return TokenSchedulerRepository.serialize_row_payload(
        PipelineRow({"blob_ref": ref}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
    )


def _enqueue(
    scheduler: TokenSchedulerRepository, member: WorkerMembershipToken, *, claimed: bool = False, ref: str = _REF, node: str = "read"
) -> TokenWorkItem:
    if claimed:
        return scheduler.enqueue_ready_claimed(
            member_token=member,
            token_id="token-0",
            row_id="row-0",
            node_id=node,
            step_index=1,
            ingest_sequence=0,
            row_payload_json=_payload(ref),
            lease_owner=member.worker_id,
            lease_seconds=60,
        )
    return scheduler.enqueue_ready(
        member_token=member,
        token_id="token-0",
        row_id="row-0",
        node_id=node,
        step_index=1,
        ingest_sequence=0,
        row_payload_json=_payload(ref),
    )


def _records(run: _Run) -> list[tuple[str, str | None, str | None, bool | None, str | None]]:
    p, a, o = payload_publications_table, payload_associations_table, payload_obligations_table
    with run.store.db.read_only_connection() as conn:
        rows = conn.execute(
            select(p.c.owner_key, a.c.field_name, a.c.sha256, a.c.critical, o.c.attempt_id)
            .outerjoin_from(p, a, p.c.publication_id == a.c.publication_id)
            .outerjoin_from(p, o, (p.c.publication_id == o.c.publication_id) & (a.c.sha256 == o.c.sha256))
            .where(p.c.owner_table == token_work_items_table.name, p.c.holder_id == run.store.run_id)
            .order_by(p.c.publication_id)
        )
        return [tuple(row) for row in rows]


@pytest.mark.parametrize("claimed", [False, True])
def test_enqueued_image_binds_exact_dependency_even_after_cold_retry(run: _Run, claimed: bool) -> None:
    item = _enqueue(run.scheduler, run.member, claimed=claimed)
    original = _records(run)
    assert len(original) == 1
    assert original[0][:4] == (item.work_item_id, _ROLE, _REF, True)
    assert original[0][4] is not None
    assert _enqueue(run.cold_scheduler(), run.member, claimed=claimed) == item
    assert _records(run) == original


def test_unusable_reference_becomes_ready_without_its_association(run: _Run) -> None:
    item = _enqueue(run.scheduler, run.member, ref="bad-ref")
    assert _enqueue(run.cold_scheduler(), run.member, ref="bad-ref") == item
    assert _records(run) == [(item.work_item_id, None, None, None, None)]
    with run.store.db.read_only_connection() as conn:
        decision = conn.execute(
            select(payload_audit_events_table).where(payload_audit_events_table.c.operation_id.startswith("refuse:"))
        ).one()
    assert decision.event_kind == PayloadAuditEventKind.DECISION
    assert decision.sha256 == sha256(_payload("bad-ref").encode()).hexdigest()
    assert decision.actor_id == run.member.worker_id
    assert "bad-ref" not in decision.evidence_json
    evidence = json.loads(decision.evidence_json)
    assert (evidence["owner_table"], evidence["owner_key"]) == ("token_work_items", work_item_id(run.member.run_id, "token-0", "read", 1))
    assert (evidence["row_id"], evidence["failure"]) == ("row-0", "invalid_blob_ref")


def test_queued_item_keeps_its_refusal_after_the_bytes_are_registered(run: _Run) -> None:
    late = b"registered after the item was queued"
    digest = sha256(late).hexdigest()
    item = _enqueue(run.scheduler, run.member, ref=digest)
    assert run.store.store(late) == digest
    assert _enqueue(run.cold_scheduler(), run.member, ref=digest) == item
    claimed = run.cold_scheduler().claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
    assert claimed is not None and claimed.work_item_id == item.work_item_id
    assert _records(run) == [(item.work_item_id, None, None, None, None)]


def test_publication_may_lack_only_what_the_run_refused_and_never_carry_more(run: _Run) -> None:
    refused = sha256(b"never registered").hexdigest()
    _enqueue(run.scheduler, run.member, ref=refused)
    declared, unknown, extra = (PayloadAssociation(_ROLE, ref, True) for ref in (_REF, "0" * 64, "1" * 64))

    def matches(ref: str, *published: PayloadAssociation) -> bool:
        manifest = run.store.dependencies.classify({"blob_ref": ref}, node_id="read")
        with run.store.db.read_only_connection() as conn:
            return require_dependency_roles_on(conn, run.store, row_id="row-0", manifest=manifest, published=published)

    assert run.store.dependencies is not None
    assert matches(_REF, declared)
    assert matches(refused)
    assert not matches(unknown.sha256)
    assert not matches(_REF, declared, extra)
    assert not matches(refused, extra)


def test_unrelated_route_declares_no_reads_and_does_not_adopt_like_named_field(run: _Run) -> None:
    item = _enqueue(run.scheduler, run.member, ref="ordinary data", node="plain")
    assert _records(run) == [(item.work_item_id, None, None, None, None)]


def test_active_run_rejects_scheduler_without_authority(run: _Run) -> None:
    with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
        _enqueue(TokenSchedulerRepository(run.store.db.engine), run.member)
    with run.store.db.read_only_connection() as conn:
        assert conn.scalar(select(token_work_items_table.c.work_item_id)) is None


def test_incomplete_prepared_manifest_cannot_publish_or_commit_an_enqueue(run: _Run) -> None:
    proof = (
        SchedulerPayloads(run.store)
        .for_member(run.member)
        .prepare(
            run_id=run.member.run_id,
            token_id="token-0",
            row_id="row-0",
            node_id="read",
            step_index=1,
            row_payload_json=_payload(),
            attempt=1,
            on_success_sink=None,
        )
    )
    assert proof is not None and proof.receipt.associations
    missing = replace(proof, seals=(), receipt=replace(proof.receipt, associations=(), obligations=()))
    with (
        patch.object(SchedulerPayloads, "prepare", return_value=missing),
        pytest.raises(AuditIntegrityError, match="Prepared scheduler payload"),
    ):
        _enqueue(run.scheduler, run.member, claimed=True)
    assert _records(run) == []
    with run.store.db.read_only_connection() as conn:
        assert conn.scalar(select(token_work_items_table.c.work_item_id)) is None


def _block(run: _Run, barrier: str = "batch", *, ref: str = _REF) -> TokenWorkItem:
    item = _enqueue(run.scheduler, run.member, claimed=True, node="plain", ref="ordinary data")
    return run.scheduler.mark_blocked(
        member_token=run.member,
        work_item_id=item.work_item_id,
        queue_key=None,
        barrier_key=barrier,
        row_payload_json=_payload(ref),
        expected_lease_owner=run.member.worker_id,
    )


@pytest.mark.parametrize("lost", ["registration", "decision"])
@pytest.mark.parametrize("step", ["claim", "hold", "rotate"])
def test_published_item_whose_evidence_is_lost_is_damage(run: _Run, step: str, lost: str) -> None:
    """The item's references were decided when it was published. Losing that evidence is never a new decision."""
    ref = _REF if lost == "registration" else sha256(b"never registered").hexdigest()
    item = _block(run, ref=ref) if step == "hold" else _enqueue(run.scheduler, run.member, claimed=step == "rotate", ref=ref)
    if step == "rotate":
        run.scheduler.mark_failed(member_token=run.member, work_item_id=item.work_item_id, expected_lease_owner=run.member.worker_id)
    refused = payload_audit_events_table.c.operation_id.startswith("refuse:")
    with run.store.db.write_connection() as conn:
        if lost == "registration":
            conn.exec_driver_sql("DROP TRIGGER trg_payload_digests_update")
            digest = payload_digests_table.c.sha256 == _REF
            conn.execute(payload_digests_table.update().where(digest).values(state="DELETED", byte_receipt=None))
        else:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_audit_events_delete")
            assert conn.execute(payload_audit_events_table.delete().where(refused)).rowcount == 1
    scheduler = run.cold_scheduler()
    with pytest.raises(PayloadAttemptError) as failure:
        if step == "claim":
            scheduler.claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
        elif step == "rotate":
            scheduler.leases.requeue_undecided_failed_work(coordination_token=run.leader)
        else:
            cold = RunPayloadStore.resume(run.store.db, binding=run.store.binding, token=run.leader, dependencies=run.store.dependencies)
            SchedulerPayloads(cold).prepare_hold(
                run_id=run.store.run_id, item_id=item.work_item_id, token_id=item.token_id, barrier_key="batch"
            )
    assert (type(failure.value) is PayloadUnregisteredError) == (lost == "decision")
    with run.store.db.read_only_connection() as conn:
        assert conn.execute(select(payload_audit_events_table).where(refused)).all() == []


def test_published_item_never_decides_its_malformed_reference_again(run: _Run) -> None:
    """The value itself shows the defect, so the item continues, but only its first commit may record a decision."""
    item = _enqueue(run.scheduler, run.member, ref="bad-ref")
    refused = payload_audit_events_table.c.operation_id.startswith("refuse:")
    with run.store.db.write_connection() as conn:
        conn.exec_driver_sql("DROP TRIGGER trg_payload_audit_events_delete")
        assert conn.execute(payload_audit_events_table.delete().where(refused)).rowcount == 1
    claimed = run.cold_scheduler().claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
    assert claimed is not None and claimed.work_item_id == item.work_item_id
    with run.store.db.read_only_connection() as conn:
        assert conn.execute(select(payload_audit_events_table).where(refused)).all() == []


def test_blocked_hold_publishes_post_traversal_payload_at_actual_barrier(run: _Run) -> None:
    item = _block(run)
    assert item.status is TokenWorkStatus.BLOCKED
    records = _records(run)
    assert len(records) == 2
    assert (item.work_item_id, _ROLE, _REF, True) in {r[:4] for r in records}
    assert (item.work_item_id, None, None, None, None) in records


def test_prior_publication_requires_exact_reconstructed_evidence_and_current_seals(run: _Run) -> None:
    store = run.store
    role = PayloadAssociation(_ROLE, _REF, True)
    original = store.prepare((role,), operation_id="write", publication_id="first", owner_table="rows", owner_key="row-0")
    with store.db.write_connection() as conn:
        original.publish_on(conn)
    resumed = RunPayloadStore.resume(store.db, binding=store.binding, token=run.leader, dependencies=store.dependencies)
    exact = resumed.prepare((role,), operation_id="write", publication_id="first", owner_table="rows", owner_key="row-0")
    assert original.receipt.obligations[0].attempt_id != exact.receipt.obligations[0].attempt_id
    with store.db.write_connection() as conn:
        exact.require_prior_on(conn)
        assert original.matches_on(conn)
        assert not exact.matches_on(conn)
    for wrong_role in (replace(role, field_name="other"), replace(role, critical=False)):
        wrong = resumed.prepare((wrong_role,), operation_id="write", publication_id="first", owner_table="rows", owner_key="row-0")
        with store.db.write_connection() as conn, pytest.raises(PayloadPublicationDiscrepancy):
            wrong.require_prior_on(conn)
    with store.db.write_connection() as conn, pytest.raises(PayloadPublicationError):
        replace(exact, seals=()).require_prior_on(conn)


def _child() -> BarrierEmission:
    return BarrierEmission(
        token_id="token-1",
        row_id="row-1",
        node_id="read",
        step_index=2,
        ingest_sequence=1,
        row_payload_json=_payload(),
    )


def _pending(index: int) -> BarrierEmission:
    return BarrierEmission(
        token_id=f"token-{index}",
        row_id=f"row-{index}",
        node_id=None,
        step_index=2,
        ingest_sequence=index,
        row_payload_json=_payload("ordinary sink data"),
        sink_name="sink",
        outcome="success",
        path="default_flow",
    )


def test_claimed_parent_sink_park_and_child_covered_atomically(run: _Run) -> None:
    original = _enqueue(run.scheduler, run.member, claimed=True)
    parked, (child,) = run.scheduler.mark_pending_sink_with_ready_children(
        member_token=run.member,
        work_item_id=original.work_item_id,
        expected_lease_owner=run.member.worker_id,
        emitted_ready=(_child(),),
        row_payload_json=_payload("ordinary sink data"),
        sink_name="sink",
        outcome="success",
        path="default_flow",
        error_hash=None,
        error_message=None,
    )
    assert parked.status is TokenWorkStatus.PENDING_SINK and child.status is TokenWorkStatus.READY
    assert {record[:4] for record in _records(run)} == {
        (original.work_item_id, _ROLE, _REF, True),
        (original.work_item_id, None, None, None),
        (child.work_item_id, _ROLE, _REF, True),
    }


def test_completion_records_fresh_ready_and_passthrough_sink_under_actual_owners(run: _Run) -> None:
    blocked = _block(run)
    assert (
        run.scheduler.complete_barrier(
            coordination_token=run.leader,
            barrier_key="batch",
            consumed_token_ids=(),
            emitted_pending_sink=(_pending(0),),
            emitted_ready=(_child(),),
            pending_sink_lease_owner=run.member.worker_id,
        )
        == 0
    )
    ready_id = work_item_id(run.store.run_id, "token-1", "read", 1)
    records = _records(run)
    assert len(records) == 4
    assert (ready_id, _ROLE, _REF, True) in {r[:4] for r in records}
    assert records.count((blocked.work_item_id, None, None, None, None)) == 2


def test_completion_publishes_generated_sink_and_rejects_inconsistent_resume_bytes(run: _Run) -> None:
    blocked = _block(run)
    assert (
        run.scheduler.complete_barrier(
            coordination_token=run.leader,
            barrier_key="batch",
            consumed_token_ids=(blocked.token_id,),
            emitted_pending_sink=(_pending(1),),
            emitted_ready=(),
            pending_sink_lease_owner=run.member.worker_id,
        )
        == 1
    )
    parked = work_item_id(run.store.run_id, "token-1", None, 1)
    assert (parked, None, None, None, None) in _records(run)
    with run.store.db.write_connection() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == parked)
            .values(row_payload_json=_payload("different ordinary data"))
        )
    with pytest.raises(PayloadPublicationDiscrepancy):
        run.cold_scheduler().claim_pending_sink(coordination_token=run.leader, lease_owner=run.leader.worker_id, lease_seconds=60)


@pytest.mark.parametrize("ended", ["failed", "expired", "holder left"])
def test_rotation_keeps_prior_evidence_and_publishes_new_attempt(run: _Run, ended: str) -> None:
    item = _enqueue(run.scheduler, run.member, claimed=True)
    if ended == "failed":
        run.scheduler.mark_failed(member_token=run.member, work_item_id=item.work_item_id, expected_lease_owner=run.member.worker_id)
        assert run.cold_scheduler().leases.requeue_undecided_failed_work(coordination_token=run.leader) == 1
    else:
        lease = {"lease_owner": "departed"} | ({"lease_expires_at": item.created_at - timedelta(minutes=5)} if ended == "expired" else {})
        with run.store.db.write_connection() as conn:
            if ended == "holder left":
                at = item.created_at
                left = {"worker_id": "departed", "run_id": run.store.run_id, "role": "follower", "status": "departed"}
                conn.execute(run_workers_table.insert().values(**left, registered_at=at, heartbeat_expires_at=at, departed_at=at))
            conn.execute(token_work_items_table.update().where(token_work_items_table.c.work_item_id == item.work_item_id).values(**lease))
        assert run.cold_scheduler().recover_expired_leases(coordination_token=run.leader) == 1
    rotated = run.cold_scheduler().claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
    assert rotated is not None and rotated.attempt == 2 and rotated.work_item_id != item.work_item_id
    assert {r[:4] for r in _records(run)} == {(item.work_item_id, _ROLE, _REF, True), (rotated.work_item_id, _ROLE, _REF, True)}


def test_cold_claim_refuses_changed_image_without_releasing_work(run: _Run) -> None:
    item = _enqueue(run.scheduler, run.member)
    with run.store.db.write_connection() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(row_payload_json=_payload() + " ")
        )
    with pytest.raises(PayloadPublicationDiscrepancy):
        run.cold_scheduler().claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
    with run.store.db.read_only_connection() as conn:
        assert conn.scalar(select(token_work_items_table.c.status)) == TokenWorkStatus.READY.value
    assert len(_records(run)) == 1


def test_blocked_journal_read_rechecks_exact_snapshot_before_restore(run: _Run) -> None:
    item = _block(run)
    assert run.cold_scheduler().list_blocked_barrier_items(run_id=run.store.run_id) == [item]
    with run.store.db.write_connection() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(row_payload_json=_payload() + " ")
        )
    with pytest.raises(PayloadPublicationDiscrepancy):
        run.cold_scheduler().list_pending_blocked_barrier_items(run_id=run.store.run_id)


@pytest.mark.parametrize("cursor", ["ready", "blocked", "failed"])
def test_changed_cursor_is_refused_before_acquiring_a_different_dependency(run: _Run, cursor: str) -> None:
    if cursor == "blocked":
        item = _block(run)
    else:
        item = _enqueue(run.scheduler, run.member, claimed=cursor == "failed")
        if cursor == "failed":
            run.scheduler.mark_failed(member_token=run.member, work_item_id=item.work_item_id, expected_lease_owner=run.member.worker_id)
    other_ref = run.store.store(b"separate payload")
    attempts = select(payload_attempts_table.c.attempt_id)
    with run.store.db.write_connection() as conn:
        original = set(conn.scalars(attempts))
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(row_payload_json=_payload(other_ref))
        )
    scheduler = run.cold_scheduler()
    with pytest.raises(PayloadPublicationDiscrepancy):
        if cursor == "blocked":
            scheduler.list_blocked_barrier_items(run_id=run.store.run_id)
        elif cursor == "failed":
            scheduler.leases.requeue_undecided_failed_work(coordination_token=run.leader)
        else:
            scheduler.claim_ready(member_token=run.member, lease_owner=run.member.worker_id, lease_seconds=60)
    with run.store.db.read_only_connection() as conn:
        assert set(conn.scalars(attempts)) == original


def test_blocked_journal_requires_authority_before_hydration(run: _Run) -> None:
    _block(run)
    unbound = TokenSchedulerRepository(run.store.db.engine)
    assert unbound.count_blocked_barrier_items(run_id=run.store.run_id) == 1
    with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
        unbound.list_pending_blocked_barrier_items(run_id=run.store.run_id)
    with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
        unbound.list_blocked_barrier_items(run_id=run.store.run_id)


def _takeover(run: _Run) -> CoordinationToken:
    db, run_id = run.store.db, run.store.run_id
    expire_leader_seat(db, run_id)
    leader = RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=80, entry_point="resume"
    )
    assert leader.leader_epoch == run.leader.leader_epoch + 1
    return leader


@pytest.mark.parametrize(
    "verb", ["recover_expired_leases", "requeue_undecided_failed_work", "adopt_blocked_barrier_item", "complete_barrier"]
)
def test_stale_payload_acquisition_preserves_scheduler_refusal(run: _Run, verb: str) -> None:
    if verb in ("recover_expired_leases", "requeue_undecided_failed_work"):
        item = _enqueue(run.scheduler, run.member, claimed=True)
        if verb == "recover_expired_leases":
            with run.store.db.write_connection() as conn:
                conn.execute(
                    token_work_items_table.update()
                    .where(token_work_items_table.c.work_item_id == item.work_item_id)
                    .values(lease_owner="departed", lease_expires_at=item.created_at - timedelta(minutes=5))
                )
        else:
            run.scheduler.mark_failed(member_token=run.member, work_item_id=item.work_item_id, expected_lease_owner=run.member.worker_id)
    else:
        item = _block(run)
    before = _records(run)
    _takeover(run)
    with pytest.raises(RunLeadershipLostError) as caught:
        if verb == "recover_expired_leases":
            run.scheduler.recover_expired_leases(coordination_token=run.leader)
        elif verb == "requeue_undecided_failed_work":
            run.scheduler.leases.requeue_undecided_failed_work(coordination_token=run.leader)
        elif verb == "adopt_blocked_barrier_item":
            run.scheduler.adopt_blocked_barrier_item(
                work_item_id=item.work_item_id,
                token_id=item.token_id,
                barrier_key="batch",
                membership=None,
                buffered_outcome=None,
                coordination_token=run.leader,
            )
        else:
            run.scheduler.complete_barrier(
                coordination_token=run.leader,
                barrier_key="batch",
                consumed_token_ids=(item.token_id,),
                emitted_ready=(_child(),),
                emitted_pending_sink=(),
            )
    assert _records(run) == before
    assert caught.value.verb == verb
    events = run_coordination_events_table.c
    with run.store.db.read_only_connection() as conn:
        refusal = conn.execute(
            select(events.worker_id, events.leader_epoch, events.context_json).where(
                events.run_id == run.store.run_id, events.event_type == "fence_refusal"
            )
        ).one()
    assert (refusal.worker_id, refusal.leader_epoch) == (run.leader.worker_id, run.leader.leader_epoch)
    assert json.loads(refusal.context_json)["verb"] == verb


@pytest.mark.parametrize("barrier", ["batch", "plain-batch"])
def test_takeover_restores_only_with_current_authority_and_fresh_coverage(run: _Run, barrier: str) -> None:
    item = _block(run, barrier)
    prior = _records(run)
    db, run_id = run.store.db, run.store.run_id
    leader = _takeover(run)
    with pytest.raises(RunLeadershipLostError if barrier == "batch" else PayloadAuthorityError):
        run.scheduler.list_blocked_barrier_items(run_id=run_id)
    active = RunPayloadStore.resume(db, binding=run.store.binding, token=leader, dependencies=run.store.dependencies)
    scheduler = make_factory(db, payload_store=active).scheduler
    assert scheduler.list_pending_blocked_barrier_items(run_id=run_id) == [item]
    assert scheduler.adopt_blocked_barrier_item(
        work_item_id=item.work_item_id,
        token_id=item.token_id,
        barrier_key=barrier,
        membership=None,
        buffered_outcome=None,
        coordination_token=leader,
    ).adopted
    assert _records(run) == prior
    attempts = payload_attempts_table.c
    with db.read_only_connection() as conn:
        acquired = (
            conn.execute(
                select(attempts.attempt_id).where(
                    attempts.worker_id == leader.worker_id,
                    attempts.seat_epoch == leader.leader_epoch,
                    attempts.state == PayloadAttemptState.SEALED,
                )
            )
            .scalars()
            .all()
        )
    if barrier == "batch":
        assert acquired and set(acquired).isdisjoint(record[4] for record in prior)
    else:
        assert acquired == []


def test_adoption_refuses_a_hold_changed_after_intake(run: _Run) -> None:
    item = _block(run)
    assert run.scheduler.list_pending_blocked_barrier_items(run_id=run.store.run_id) == [item]
    with run.store.db.write_connection() as conn:
        conn.execute(
            token_work_items_table.update()
            .where(token_work_items_table.c.work_item_id == item.work_item_id)
            .values(row_payload_json=_payload() + " ")
        )
    with pytest.raises(PayloadPublicationDiscrepancy):
        run.scheduler.adopt_blocked_barrier_item(
            work_item_id=item.work_item_id,
            token_id=item.token_id,
            barrier_key="batch",
            membership=None,
            buffered_outcome=None,
            coordination_token=run.leader,
        )
    with run.store.db.read_only_connection() as conn:
        assert conn.execute(select(token_work_items_table.c.barrier_adopted_epoch)).scalar_one() is None
