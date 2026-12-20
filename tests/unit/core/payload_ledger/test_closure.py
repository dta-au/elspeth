"""Exact, resumable payload closure decisions across independently committed pages."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts import RunStatus
from elspeth.contracts.payload_admission import ClaimRequest
from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_adjacency_table as adjacency
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as due
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger import closure
from elspeth.core.payload_ledger.admission import admit_run_on
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.publication import SourceLoadDeclaration
from tests.unit.core.payload_ledger.test_admission import _RUN, _header, _reserve
from tests.unit.core.payload_ledger.test_publication import _source_fields

X = "1" * 64
Y = "2" * 64
Z = "3" * 64
_STAMP = datetime(2025, 1, 1, tzinfo=UTC)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture
def suppress_admission(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_admission BEFORE UPDATE ON payload_work WHEN NEW.state='ADMITTED' BEGIN SELECT RAISE(IGNORE); END"
        )


def _retired_stage(conn: Connection, binding: PayloadBinding, *keys: str, retirement_id: str | None = None) -> None:
    """Establish real DUE receipts on an unpublished, sealed staging attempt."""
    from elspeth.contracts.payload_admission import VerifiedMember
    from elspeth.core.payload_ledger.attempts import seal_on
    from elspeth.core.payload_ledger.authority import retire_staging_on
    from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on

    stage = reserve_holder_on(
        conn,
        binding,
        kind=PayloadHolderKind.RUN,
        holder_id="stage",
        owner_id="owner",
        request_id="request",
        expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
    )
    pending = claim_on(conn, binding, stage, attempt_id=uuid4().hex, members=tuple(ClaimRequest(key, True) for key in keys))
    seal_on(
        conn,
        binding,
        pending,
        verified=tuple(VerifiedMember.for_attempt(pending, item, byte_receipt=item.byte_receipt or "receipt") for item in pending.members),
    )
    retire_staging_on(conn, binding, stage, retirement_id="closed")
    candidates = [c for c in retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn)) if c.holder == stage.holder]
    assert {c.sha256 for c in candidates} == set(keys)
    for i, candidate in enumerate(candidates):
        retire_on(conn, binding, candidate, actor_id="planner", retirement_id=retirement_id or f"due-{i}")


def _start(db: LandscapeDB, binding: PayloadBinding, key: str = X) -> closure.ClosurePlan:
    with db.write_connection() as conn:
        candidates = closure.due_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
        (seed,) = [candidate for candidate in candidates if candidate.sha256 == key]
        return closure.begin_closure_on(conn, binding, seed=seed, work_id="group", planner_id="first")


def _drive(db: LandscapeDB, binding: PayloadBinding, plan: closure.ClosurePlan) -> closure.ClosurePlan:
    for _ in range(40):
        with db.write_connection() as conn:
            plan = closure.advance_closure_on(conn, binding, plan, limit=1)
        if plan.state in ("WITHDRAWN", "APPROVED"):
            return plan
    pytest.fail(f"Closure did not finish preparation: {plan!r}")


def _record_terminal(conn: Connection, key: str, *, inconsistent: bool = False) -> None:
    """Model the issuer's committed exact receipt. No storage action is issued here."""
    now = read_landscape_decision_time(conn)
    receipt = uuid4().hex
    assert (
        conn.execute(
            digests.update()
            .where(digests.c.sha256 == key, digests.c.state == "DELETING")
            .values(state="DELETED", purge_epoch=None, byte_receipt=None, protection_hint=0)
        ).rowcount
        == 1
    )
    assert (
        conn.execute(
            reservations.update()
            .where(reservations.c.sha256 == key, reservations.c.state == "HELD")
            .values(state="SETTLED", disposition_id=receipt, disposed_at=now)
        ).rowcount
        == 1
    )
    assert (
        conn.execute(
            members.update()
            .where(members.c.sha256 == key, members.c.state == "RESERVED")
            .values(state="SETTLED", terminal_id="wrong" if inconsistent else receipt, settled_at=now)
        ).rowcount
        == 1
    )


def _admitted(ledger_db: LandscapeDB, graph: PayloadBinding) -> closure.ClosurePlan:
    from elspeth.core.payload_ledger.issuance import open_epoch_on

    plan = _drive(ledger_db, graph, _start(ledger_db, graph))
    assert plan.state == "APPROVED"
    with ledger_db.write_connection() as conn:
        epoch = open_epoch_on(conn, graph, epoch_id="epoch", executor_id="executor", storage="local")
        plan = closure.admit_closure_on(conn, graph, plan, epoch=epoch)
        assert plan.state == "ADMITTED"
    return plan


class ClosureCases:
    @pytest.fixture
    def graph(self, ledger_db: LandscapeDB, tmp_path: Path) -> PayloadBinding:
        """Two actual source loads, one shared three-member component, all references retired."""
        from elspeth.core.payload_ledger.retirement import retirement_page_on
        from tests.unit.core.payload_ledger.test_retirement import _finish, _retire, _writer

        writer = _writer(ledger_db, tmp_path)
        seals = (writer.seal(X, Y, Z),)
        with writer.transaction() as conn:
            for key in ("p1", "p2"):
                writer.publish(
                    conn, seals, _source_fields(X, Y, Z), operation=key, publication_id=key, source=SourceLoadDeclaration(X, Y, Z)
                )
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            candidates = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        assert [c.sha256 for c in candidates] == [X, Y, Z]
        for i, candidate in enumerate(candidates):
            _retire(writer, candidate, retirement_id=f"retire-{i}")
        return writer.binding

    @pytest.fixture
    def binding(self, ledger_db: LandscapeDB, tmp_path: Path) -> PayloadBinding:
        return provision_payload_root(ledger_db, tmp_path / "payloads")

    def test_durable_seed_keyset_and_exclusive_recovery(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X, Y, Z)
        with ledger_db.write_connection() as conn:
            first, second = closure.due_page_on(conn, binding, cutoff=_STAMP, limit=2)
            assert (first.sha256, second.sha256) == (X, Y)
            (third,) = closure.due_page_on(conn, binding, cutoff=_STAMP, after=second.cursor, limit=2)
            assert third.sha256 == Z
            one = closure.begin_closure_on(conn, binding, seed=first, work_id="one", planner_id="old")
            with pytest.raises(closure.PayloadClosureError):
                closure.begin_closure_on(conn, binding, seed=first, work_id="again", planner_id="other")
            with pytest.raises(closure.PayloadClosureError):
                closure.begin_closure_on(conn, binding, seed=replace(second, incarnation=2), work_id="wrong", planner_id="old")
        with ledger_db.write_connection() as conn:
            assert closure.pending_closures_on(conn, binding, limit=1) == (one,)
            assert conn.execute(select(members.c.sha256, members.c.incarnation, members.c.discovery_ordinal)).one() == (X, 1, 0)
            assert conn.execute(select(due.c.work_id, due.c.revision).where(due.c.sha256 == X)).one() == ("one", 2)
            takeover = closure.recover_closure_on(conn, binding, one, planner_id="new")
            assert takeover.revision == one.revision + 1
        with ledger_db.write_connection() as conn:
            with pytest.raises(closure.PayloadClosureError):
                closure.advance_closure_on(conn, binding, one, limit=1)
            with pytest.raises(closure.PayloadClosureError):
                closure.recover_closure_on(conn, binding, one, planner_id="third")
            with pytest.raises(PayloadBindingError):
                closure.advance_closure_on(conn, replace(binding, store_id="wrong"), takeover)
            assert conn.execute(select(work.c.planner_id, work.c.revision)).one() == ("new", 2)
            assert conn.scalar(select(members.c.state)) == "QUEUED"

    def test_wrong_topology_withdraws_and_requeues_instead_of_freezing(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        from elspeth.core.landscape.schema import payload_topology_table as topology

        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X)
            (seed,) = closure.due_page_on(conn, binding, cutoff=_STAMP)
            plan = closure.begin_closure_on(conn, binding, seed=seed, work_id="stale", planner_id="worker")
        with ledger_db.write_connection() as conn:
            conn.execute(topology.insert().values(namespace=binding.namespace, revision=1))
        for _ in range(4):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, binding, plan, limit=1)
                if plan.state == "WITHDRAWN":
                    break
        assert plan.state == "WITHDRAWN"
        with ledger_db.write_connection() as conn:
            assert conn.scalar(select(members.c.state)) == "RELEASED"
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
            assert closure.pending_closures_on(conn, binding) == ()
            (fresh,) = closure.due_page_on(conn, binding, cutoff=_STAMP)
            assert fresh.revision == 3 and fresh.sha256 == X
            with pytest.raises(closure.PayloadClosureError):
                closure.begin_closure_on(conn, binding, seed=seed, work_id="stale-retry", planner_id="worker")
            assert closure.begin_closure_on(conn, binding, seed=fresh, work_id="retry", planner_id="new").topology_revision == 1

    def test_singleton_cannot_skip_independent_coverage(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X)
            (seed,) = closure.due_page_on(conn, binding, cutoff=_STAMP)
            plan = closure.begin_closure_on(conn, binding, seed=seed, work_id="single", planner_id="worker")
        for state in ("DISCOVERED", "FROZEN", "VERIFIED"):
            with ledger_db.write_connection() as conn:
                before = plan
                plan = closure.advance_closure_on(conn, binding, plan, limit=1)
                with pytest.raises(closure.PayloadClosureError):
                    closure.advance_closure_on(conn, binding, before, limit=1)
                assert conn.scalar(select(members.c.state)) == state
                assert conn.scalar(select(digests.c.state)) == "ACTIVE"
        assert plan.state == "APPROVED"
        assert plan.verified_count == plan.member_count == 1
        with ledger_db.write_connection() as conn, pytest.raises(closure.PayloadClosureError):
            closure.advance_closure_on(conn, binding, plan, limit=1)

    @pytest.mark.parametrize("origin", ["ACTIVE", "DELETED", "ABSENT"])
    def test_reconcile_still_requires_all_checks(self, ledger_db: LandscapeDB, binding: PayloadBinding, origin: str) -> None:
        with ledger_db.write_connection() as conn:
            if origin != "ABSENT":
                conn.execute(digests.insert().values(namespace=binding.namespace, sha256=X, incarnation=5, state=origin, protection_hint=0))
            plan = closure.begin_reconcile_on(conn, binding, sha256=X, work_id="check", planner_id="worker")
        for _ in range(3):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, binding, plan, limit=1)
        assert plan.kind == "RECONCILE" and plan.state == "APPROVED"
        assert plan.seed_incarnation == (1 if origin == "ABSENT" else 5)
        with ledger_db.connection() as conn:
            assert conn.scalar(select(digests.c.state)) == (None if origin == "ABSENT" else origin)

    def test_completed_run_due_selection_uses_cutoff_and_terminal_status(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            completed = conn.execute(select(runs_table.c.completed_at)).scalar_one().replace(tzinfo=UTC)
            assert closure.due_page_on(conn, graph, cutoff=completed) == ()
            cutoff = completed + timedelta(seconds=1)
            assert [s.sha256 for s in closure.due_page_on(conn, graph, cutoff=cutoff)] == [X, Y, Z]
            conn.execute(runs_table.update().values(status=RunStatus.INTERRUPTED))
            assert closure.due_page_on(conn, graph, cutoff=cutoff) == ()

    def test_oversized_closure_finishes_over_invocations(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        plan = _start(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            plan = closure.advance_closure_on(conn, graph, plan, limit=1)
            assert plan.member_count == 2
            assert set(conn.execute(select(members.c.sha256, members.c.cursor_sha256))) == {(X, Y), (Y, None)}
            old = plan
        with ledger_db.write_connection() as conn:
            (resumable,) = closure.pending_closures_on(conn, graph)
            plan = closure.recover_closure_on(conn, graph, resumable, planner_id="replacement")
            with pytest.raises(closure.PayloadClosureError):
                closure.advance_closure_on(conn, graph, old)
        cursors = []
        for _ in range(25):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, graph, plan, limit=1)
                assert plan.member_count <= 3
                assert conn.scalar(select(reservations.c.work_id)) is None
                cursors.extend(conn.scalars(select(members.c.sha256).where(members.c.cursor_publication_id == "p1")))
            if plan.state == "APPROVED":
                break
        assert plan.state == "APPROVED"
        assert cursors == [X, Y, Z]
        assert plan.member_count == plan.verified_count == 3
        with ledger_db.write_connection() as conn:
            assert set(conn.execute(select(members.c.sha256, members.c.parent_sha256, members.c.state))) == {
                (X, None, "VERIFIED"),
                (Y, X, "VERIFIED"),
                (Z, X, "VERIFIED"),
            }
            epoch = open_epoch_on(conn, graph, epoch_id="epoch", executor_id="executor", storage="local")
        for n in range(1, 4):
            with ledger_db.write_connection() as conn:
                if n == 2:
                    before = plan
                    plan = closure.recover_closure_on(conn, graph, plan, planner_id="another")
                    with pytest.raises(closure.PayloadClosureError):
                        closure.admit_closure_on(conn, graph, before, epoch=epoch, limit=1)
                plan = closure.admit_closure_on(conn, graph, plan, epoch=epoch, limit=1)
            with ledger_db.connection() as conn:
                assert set(conn.scalars(select(reservations.c.sha256))) == set((X, Y, Z)[:n])
                assert set(conn.scalars(select(digests.c.sha256).where(digests.c.state == "DELETING"))) == set((X, Y, Z)[:n])
                assert plan.state == ("APPROVED" if n < 3 else "ADMITTED")

    @pytest.mark.parametrize("problem", ["lost_member", "skipped_member", "lost_edge", "wrong_ordinal"])
    def test_incomplete_closure_is_quarantined(self, ledger_db: LandscapeDB, graph: PayloadBinding, problem: str) -> None:
        plan = _start(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            if problem in ("lost_member", "skipped_member"):
                # A seemingly complete cursor and count disagree with independent graph evidence.
                conn.execute(members.update().values(state="DISCOVERED"))
                if problem == "skipped_member":
                    conn.execute(members.update().values(cursor_sha256="f" * 64))
            elif problem == "lost_edge":
                conn.execute(adjacency.update().where(adjacency.c.right_sha256 == Z).values(retired_by=plan.work_id))
            else:
                conn.execute(
                    members.insert().values(
                        namespace=graph.namespace,
                        sha256=Y,
                        incarnation=1,
                        work_id=plan.work_id,
                        state="QUEUED",
                        discovery_ordinal=8,
                        parent_sha256=X,
                    )
                )
        plan = _drive(ledger_db, graph, plan)
        assert plan.state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            issue = conn.execute(
                select(quarantine.c.sha256, events.c.evidence_json).join(events, quarantine.c.original_event_id == events.c.event_id)
            ).one()
            assert issue.sha256 in (X, Y, Z)
            assert "closure" in issue.evidence_json
            assert conn.execute(select(reservations)).first() is None
            assert set(conn.scalars(select(digests.c.state))) == {"ACTIVE"}

    def test_competing_pending_attempt_withdraws_entire_component(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        plan = _start(ledger_db, graph, Y)
        with ledger_db.write_connection() as conn:
            owner = reserve_holder_on(
                conn,
                graph,
                kind=PayloadHolderKind.RUN,
                holder_id="live",
                owner_id="live",
                request_id="other",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
            claim_on(conn, graph, owner, attempt_id=uuid4().hex, members=(ClaimRequest(Z, True),))
        plan = _drive(ledger_db, graph, plan)
        assert plan.state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            assert set(conn.execute(select(members.c.sha256, members.c.state))) == {(X, "RELEASED"), (Y, "RELEASED"), (Z, "RELEASED")}
            assert conn.execute(select(quarantine)).first() is None
            assert set(conn.scalars(select(due.c.work_id))) == {None}
            assert set(conn.scalars(select(digests.c.state))) == {"ACTIVE"}

    def test_incomplete_preparation_refuses_reservation_and_disposal(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X)
            epoch = open_epoch_on(conn, binding, epoch_id="epoch", executor_id="executor", storage="local")
        plan = _start(ledger_db, binding)
        with ledger_db.write_connection() as conn:
            with pytest.raises(closure.PayloadClosureError):
                closure.admit_closure_on(conn, binding, plan, epoch=epoch)
            with pytest.raises(closure.PayloadClosureError):
                closure.finish_closure_on(conn, binding, plan)
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
            assert conn.execute(select(reservations)).first() is None
            assert conn.scalar(select(due.c.state)) == "DUE"

    def test_reconcile_cannot_retire_a_linked_group(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            plan = closure.begin_reconcile_on(conn, graph, sha256=Y, work_id="check", planner_id="worker")
        plan = _drive(ledger_db, graph, plan)
        assert plan.state == "WITHDRAWN" and plan.member_count == 3
        with ledger_db.connection() as conn:
            assert set(conn.scalars(select(due.c.work_id))) == {None}
            assert set(conn.scalars(select(adjacency.c.retired_by))) == {None}
            assert set(conn.scalars(select(edges.c.settled_by))) == {None}
            assert conn.execute(select(reservations)).first() is None
            assert conn.execute(select(quarantine)).first() is None

    def test_settling_old_group_keeps_revival_and_exact_old_receipts(
        self, ledger_db: LandscapeDB, graph: PayloadBinding, tmp_path: Path
    ) -> None:
        from elspeth.contracts.payload_admission import VerifiedMember
        from elspeth.core.payload_ledger.attempts import seal_on
        from elspeth.core.payload_ledger.protection import PayloadProtectionError
        from elspeth.core.payload_ledger.publication import matches_publication_on
        from tests.unit.core.payload_ledger.test_retirement import _writer

        plan = _admitted(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            _record_terminal(conn, X)
        with ledger_db.write_connection() as conn:
            with pytest.raises(closure.PayloadClosureError):
                closure.finish_closure_on(conn, graph, plan, limit=1)
            assert set(conn.scalars(select(adjacency.c.retired_by))) == {None}
            assert closure.due_page_on(conn, graph, cutoff=read_landscape_decision_time(conn)) == ()
            with pytest.raises(closure.PayloadClosureError):
                closure.begin_reconcile_on(conn, graph, sha256=X, work_id="again", planner_id="any")
        writer = _writer(ledger_db, tmp_path, run_id="writer")
        child = "4" * 64
        with writer.transaction() as conn:
            with pytest.raises(PayloadProtectionError):
                claim_on(conn, graph, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True), ClaimRequest(Y, True)))
            pending = claim_on(
                conn, graph, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True), ClaimRequest(child, True))
            )
        assert pending.members[0].incarnation == 2
        with writer.transaction() as conn:
            proof = tuple(VerifiedMember.for_attempt(pending, item, byte_receipt="fresh") for item in pending.members)
            seal = seal_on(conn, graph, pending, verified=proof)
        with writer.transaction() as conn:
            fresh = writer.publish(
                conn,
                (seal,),
                _source_fields(X, child, child),
                source=SourceLoadDeclaration(X, child, child),
                operation="fresh",
                publication_id="fresh",
            )
        with ledger_db.write_connection() as conn:
            assert matches_publication_on(conn, fresh)
            _record_terminal(conn, Y)
            _record_terminal(conn, Z)
        remaining = 4
        for i in range(30):
            with ledger_db.write_connection() as conn:
                if i == 1:
                    before = plan
                    plan = closure.recover_closure_on(conn, graph, plan, planner_id="new")
                    with pytest.raises(closure.PayloadClosureError):
                        closure.finish_closure_on(conn, graph, before, limit=1)
                plan = closure.finish_closure_on(conn, graph, plan, limit=1)
                rows = conn.execute(select(edges.c.right_sha256).where(edges.c.left_incarnation == 1, edges.c.settled_by.is_(None))).all()
                assert 0 <= remaining - len(rows) <= 1
                remaining = len(rows)
                assert {row.right_sha256 for row in rows} == set(
                    conn.scalars(
                        select(adjacency.c.right_sha256).where(adjacency.c.left_incarnation == 1, adjacency.c.retired_by.is_(None))
                    )
                )
            if plan.state == "COMPLETE":
                break
        assert plan.state == "COMPLETE"
        with ledger_db.write_connection() as conn:
            assert closure.pending_closures_on(conn, graph) == ()
            assert set(conn.execute(select(due.c.state, due.c.work_id, due.c.revision))) == {("DONE", plan.work_id, 3)}
            assert set(conn.scalars(select(edges.c.settled_by).where(edges.c.left_incarnation == 1))) == {plan.work_id}
            assert set(conn.scalars(select(obligations.c.settled_by).where(obligations.c.publication_id != "fresh"))) == {plan.work_id}
            assert set(conn.scalars(select(adjacency.c.retired_by).where(adjacency.c.left_incarnation == 1))) == {plan.work_id}
            assert matches_publication_on(conn, fresh)
            assert conn.execute(
                select(adjacency.c.left_incarnation, adjacency.c.right_sha256).where(adjacency.c.retired_by.is_(None))
            ).one() == (2, child)
            assert set(conn.execute(select(members.c.incarnation, members.c.state))) == {(1, "DISPOSED")}
            assert conn.execute(
                select(digests.c.state, digests.c.incarnation, digests.c.byte_receipt).where(digests.c.sha256 == X)
            ).one() == ("ACTIVE", 2, "fresh")
            assert conn.execute(select(quarantine)).first() is None

    def test_mismatched_terminal_receipt_preserves_group_evidence(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        plan = _admitted(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            for key in (X, Y, Z):
                _record_terminal(conn, key, inconsistent=key == X)
        with ledger_db.write_connection() as conn:
            plan = closure.finish_closure_on(conn, graph, plan)
        assert plan.state == "ADMITTED"
        with ledger_db.connection() as conn:
            assert conn.scalar(select(quarantine.c.sha256)) == X
            assert set(conn.scalars(select(edges.c.settled_by))) == {None}
            assert set(conn.scalars(select(obligations.c.settled_by))) == {None}
            assert set(conn.scalars(select(due.c.state))) == {"DUE"}

    def test_retired_share_uses_a_separate_nomination_budget(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.pins import close_grant_on
        from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on
        from tests.unit.core.payload_ledger.test_pins import make_share

        share = make_share(ledger_db, tmp_path)
        binding = share.binding
        with ledger_db.write_connection() as conn:
            grant = share.activate(conn).grant
            assert closure.due_share_page_on(conn, binding, cutoff=_STAMP) == ()
            close_grant_on(conn, binding, grant, retirement_id="closed")
        with ledger_db.write_connection() as conn:
            candidates = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
            assert len(candidates) == 2
            for i, candidate in enumerate(candidates):
                retire_on(conn, binding, candidate, retirement_id=f"due-{i}", actor_id="owner")
        with ledger_db.write_connection() as conn:
            assert closure.due_page_on(conn, binding, cutoff=_STAMP) == ()
            (first,) = closure.due_share_page_on(conn, binding, cutoff=_STAMP, limit=1)
            (second,) = closure.due_share_page_on(conn, binding, cutoff=_STAMP, after=first.cursor)
            assert [first.sha256, second.sha256] == [c.sha256 for c in candidates]
            plan = closure.begin_closure_on(conn, binding, seed=second, work_id="share", planner_id="worker")
            closure.require_seed_on(conn, binding, work_id=plan.work_id, sha256=second.sha256, incarnation=1, cutoff=_STAMP)
            with pytest.raises(closure.PayloadClosureError):
                closure.require_seed_on(conn, binding, work_id=plan.work_id, sha256=first.sha256, incarnation=1, cutoff=_STAMP)
        assert _drive(ledger_db, binding, plan).state == "APPROVED"

    def test_retired_cancelled_staging_is_separate_from_an_interrupted_runnable(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.contracts.payload_identity import PayloadRunMode
        from elspeth.core.landscape.schema import run_coordination_table
        from tests.unit.core.payload_ledger.test_admission import _PERMIT, _seal

        request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
        _seal(ledger_db, request, "a")
        cancelled = replace(request, mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=cancelled, permit=_PERMIT) as result:
            _header(conn, result)
            conn.execute(run_coordination_table.insert().values(run_id=_RUN, leader_epoch=1, updated_at=read_landscape_decision_time(conn)))
        with ledger_db.write_connection() as conn:
            from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on

            (candidate,) = retirement_page_on(conn, request.binding, cutoff=read_landscape_decision_time(conn))
            retire_on(conn, request.binding, candidate, retirement_id="retired", actor_id="worker")
            (first,) = closure.due_page_on(conn, request.binding, cutoff=_STAMP)
            assert first.sha256 == "a" * 64

    @pytest.mark.parametrize("skew", [False, True])
    def test_false_zero_hint_or_older_sealed_member_quarantines(self, ledger_db: LandscapeDB, binding: PayloadBinding, skew: bool) -> None:
        from elspeth.contracts.payload_admission import VerifiedMember
        from elspeth.core.payload_ledger.attempts import seal_on
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X)
            owner = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id="observed",
                owner_id="worker",
                request_id="observed",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
            pending = claim_on(conn, binding, owner, attempt_id=uuid4().hex, members=(ClaimRequest(X, False),))
        with ledger_db.write_connection() as conn:
            seal_on(conn, binding, pending, verified=(VerifiedMember.for_attempt(pending, pending.members[0], byte_receipt="receipt"),))
            if skew:
                # Only the incarnation differs. The receipt and positive hint still agree.
                epoch = open_epoch_on(conn, binding, epoch_id="old", executor_id="old", storage="local")
                conn.execute(digests.update().values(state="DELETING", purge_epoch=epoch.epoch_id))
                conn.execute(digests.update().values(state="DELETED", purge_epoch=None, byte_receipt=None))
                conn.execute(digests.update().values(state="ACTIVE", incarnation=2))
                conn.execute(digests.update().values(byte_receipt="receipt"))
            else:
                conn.execute(digests.update().values(protection_hint=0))
            assert conn.execute(select(claims.c.state, claims.c.incarnation).where(claims.c.retirement_id.is_(None))).one() == ("SEALED", 1)
            assert conn.execute(select(digests.c.incarnation, digests.c.protection_hint)).one() == ((2, 1) if skew else (1, 0))
            plan = closure.begin_reconcile_on(conn, binding, sha256=X, work_id="check", planner_id="worker")
        plan = _drive(ledger_db, binding, plan)
        assert plan.state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            (evidence,) = conn.execute(
                select(events.c.evidence_json).join(quarantine, quarantine.c.original_event_id == events.c.event_id)
            ).one()
            assert json.loads(evidence)["reason"] == ("closure_protection_incarnation_skew" if skew else "closure_protection_inconsistent")
            assert conn.scalar(select(digests.c.state)) == "ACTIVE"
            assert conn.scalar(select(due.c.work_id)) is None
            assert conn.execute(select(reservations)).first() is None

    def test_partial_freeze_holds_only_frozen_members_then_releases_on_topology_change(
        self, ledger_db: LandscapeDB, graph: PayloadBinding
    ) -> None:
        from elspeth.core.landscape.schema import payload_topology_table as topology
        from elspeth.core.payload_ledger.protection import PayloadProtectionError, require_open_on

        plan = _start(ledger_db, graph)
        for _ in range(12):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, graph, plan, limit=1)
            if plan.verified_count == 1:
                break
        assert plan.state == "DISCOVERING" and plan.verified_count == 1
        with ledger_db.write_connection() as conn:
            with pytest.raises(PayloadProtectionError):
                require_open_on(conn, graph, sha256=X, incarnation=1)
            require_open_on(conn, graph, sha256=Y, incarnation=1)
            conn.execute(topology.update().values(revision=topology.c.revision + 1))
        with ledger_db.write_connection() as conn:
            plan = closure.advance_closure_on(conn, graph, plan, limit=1)
            assert plan.state == "WITHDRAWING"
        for i in range(1, 4):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, graph, plan, limit=1)
                assert len(conn.execute(select(members.c.sha256).where(members.c.state == "RELEASED")).all()) == i
        assert plan.state == "WITHDRAWN"
        with ledger_db.write_connection() as conn:
            require_open_on(conn, graph, sha256=X, incarnation=1)
            assert set(conn.scalars(select(due.c.work_id))) == {None}
            assert conn.execute(select(quarantine)).first() is None
            assert conn.execute(select(reservations)).first() is None

    def test_ordered_pending_recovery_is_independent_of_due_cap(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X, Y, Z)
            x, y = closure.due_page_on(conn, binding, cutoff=_STAMP, limit=2)
            first = closure.begin_closure_on(conn, binding, seed=x, work_id="first", planner_id="a")
            second = closure.begin_closure_on(conn, binding, seed=y, work_id="second", planner_id="b")
        with ledger_db.write_connection() as conn:
            assert closure.pending_closures_on(conn, binding, limit=1) == (first,)
            assert closure.pending_closures_on(conn, binding, after=first.cursor, limit=1) == (second,)
            assert closure.pending_closures_on(conn, binding, after=second.cursor, limit=1) == ()
            (remaining,) = closure.due_page_on(conn, binding, cutoff=_STAMP, limit=1)
            assert remaining.sha256 == Z
            for bad_limit in (0, 101, True):
                with pytest.raises(closure.PayloadClosureError):
                    closure.advance_closure_on(conn, binding, first, limit=bad_limit)
            with pytest.raises(closure.PayloadClosureError):
                closure.advance_closure_on(conn, binding, replace(first, revision=True), limit=1)
            assert closure.pending_closures_on(conn, binding) == (first, second)

    @pytest.mark.parametrize("defect", ["missing_mark", "missing_clamp", "missing_decision", "changed_terminal", "valid"])
    def test_reconcile_requires_every_exact_d19_mark_and_clamp(self, ledger_db: LandscapeDB, tmp_path: Path, defect: str) -> None:
        from elspeth.contracts.enums import ReproducibilityGrade
        from elspeth.contracts.payload_identity import PayloadAssociation
        from elspeth.core.payload_ledger.issuance import open_epoch_on
        from elspeth.core.payload_ledger.retirement import retirement_page_on
        from tests.unit.core.payload_ledger.test_retirement import _finish, _retire, _writer

        writer = _writer(ledger_db, tmp_path)
        binding = writer.binding
        if defect in ("valid", "missing_clamp", "changed_terminal"):
            seal = writer.seal(X)
            with writer.transaction() as conn:
                writer.publish(conn, (seal,), (PayloadAssociation("x", X, True),))
            cutoff = _finish(writer)
            with ledger_db.write_connection() as conn:
                (candidate,) = retirement_page_on(conn, binding, cutoff=cutoff)
            _retire(writer, candidate, retirement_id="late")
        with ledger_db.write_connection() as conn:
            # First keyset page is an unrelated but valid receipt for the same bytes.
            _retired_stage(conn, binding, X)
            if defect == "missing_clamp":
                conn.execute(runs_table.update().values(reproducibility_grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE))
            elif defect == "changed_terminal":
                conn.execute(runs_table.update().values(status=RunStatus.FAILED))
            elif defect in ("missing_mark", "missing_decision"):
                now = read_landscape_decision_time(conn)
                conn.execute(
                    runs_table.update().values(
                        status=RunStatus.COMPLETED,
                        completed_at=_STAMP,
                        payloads_purged_at=None if defect == "missing_mark" else now,
                        reproducibility_grade=ReproducibilityGrade.ATTRIBUTABLE_ONLY,
                    )
                )
                conn.execute(
                    due.insert().values(
                        retirement_id="late",
                        namespace=binding.namespace,
                        kind="RUN",
                        holder_id=writer.authority.holder.holder_id,
                        generation=writer.authority.holder.generation,
                        sha256=X,
                        incarnation=1,
                        critical=True,
                        decision_hash=X,
                        retired_at=now,
                        state="DUE",
                        revision=1,
                    )
                )
            plan = closure.begin_reconcile_on(conn, binding, sha256=X, work_id="check", planner_id="worker")
        plan = _drive(ledger_db, binding, plan)
        if defect != "valid":
            assert plan.state == "WITHDRAWN"
            with ledger_db.connection() as conn:
                assert conn.scalar(select(quarantine.c.sha256)) == X
                assert set(conn.scalars(select(due.c.state))) == {"DUE"}
                assert conn.scalar(select(digests.c.state)) == "ACTIVE"
                assert conn.execute(select(reservations)).first() is None
            return
        assert plan.state == "APPROVED"
        with ledger_db.write_connection() as conn:
            epoch = open_epoch_on(conn, binding, epoch_id="epoch", executor_id="executor", storage="local")
            plan = closure.admit_closure_on(conn, binding, plan, epoch=epoch)
        with ledger_db.write_connection() as conn:
            _record_terminal(conn, X)
        with ledger_db.write_connection() as conn:
            plan = closure.finish_closure_on(conn, binding, plan, limit=1)
            assert plan.state == "ADMITTED"
            assert set(conn.scalars(select(due.c.state))) == {"DUE", "DONE"}
        with ledger_db.write_connection() as conn:
            plan = closure.finish_closure_on(conn, binding, plan, limit=1)
            assert plan.state == "COMPLETE"
            assert set(conn.execute(select(due.c.state, due.c.work_id))) == {("DONE", plan.work_id)}
            assert conn.execute(select(quarantine)).first() is None

    @pytest.mark.parametrize(("rid", "expected"), [("a", ["a", "p1"]), ("q", ["p1", "q"])])
    def test_frozen_evidence_cursor_resumes_both_streams_in_db_order(
        self, ledger_db: LandscapeDB, graph: PayloadBinding, rid: str, expected: list[str]
    ) -> None:
        plan = _start(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, graph, X, retirement_id=rid)
        observed = []
        for _ in range(24):
            with ledger_db.write_connection() as conn:
                plan = closure.advance_closure_on(conn, graph, plan, limit=1)
                cursor = conn.scalar(select(members.c.cursor_publication_id).where(members.c.sha256 == X))
            if cursor is not None:
                observed.append(cursor)
                with ledger_db.write_connection() as conn:
                    (recovered,) = closure.pending_closures_on(conn, graph)
                    plan = closure.recover_closure_on(conn, graph, recovered, planner_id=f"resume-{cursor}")
            if plan.state == "APPROVED":
                break
        assert plan.state == "APPROVED"
        assert observed == expected

    @pytest.mark.parametrize("partial", [False, True])
    def test_late_inconsistency_never_admits_or_releases_a_held_reservation(
        self, ledger_db: LandscapeDB, graph: PayloadBinding, partial: bool
    ) -> None:
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        plan = _drive(ledger_db, graph, _start(ledger_db, graph))
        assert plan.state == "APPROVED"
        with ledger_db.write_connection() as conn:
            epoch = open_epoch_on(conn, graph, epoch_id="epoch", executor_id="executor", storage="local")
            if partial:
                plan = closure.admit_closure_on(conn, graph, plan, epoch=epoch, limit=1)
                assert plan.state == "APPROVED"
        with ledger_db.write_connection() as conn:
            conn.execute(digests.update().where(digests.c.sha256 == Z).values(protection_hint=1))
        with ledger_db.write_connection() as conn:
            plan = closure.admit_closure_on(conn, graph, plan, epoch=epoch)
        if partial:
            assert plan.state == "APPROVED"
        else:
            assert plan.state == "WITHDRAWING"
            plan = _drive(ledger_db, graph, plan)
            assert plan.state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            assert conn.scalar(select(quarantine.c.sha256)) == Z
            assert set(conn.scalars(select(reservations.c.sha256))) == ({X} if partial else set())
            assert set(conn.scalars(select(digests.c.sha256).where(digests.c.state == "DELETING"))) == ({X} if partial else set())
            assert set(conn.scalars(select(due.c.state))) == {"DUE"}

    def test_lost_verified_tail_prevents_first_reservation(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        plan = _drive(ledger_db, graph, _start(ledger_db, graph))
        assert plan.state == "APPROVED"
        with ledger_db.write_connection() as conn:
            epoch = open_epoch_on(conn, graph, epoch_id="epoch", executor_id="executor", storage="local")
            # A stale count and even a full first page plus lookahead appear valid.
            conn.execute(members.update().where(members.c.sha256 == Z).values(state="RELEASED"))
        with ledger_db.write_connection() as conn:
            plan = closure.admit_closure_on(conn, graph, plan, epoch=epoch, limit=1)
        assert plan.state == "WITHDRAWING"
        with ledger_db.connection() as conn:
            assert conn.execute(select(reservations)).first() is None
            assert set(conn.scalars(select(digests.c.state))) == {"ACTIVE"}
            assert conn.execute(select(quarantine.c.sha256)).one() == (X,)

    def test_missing_final_cas_rolls_back_reservations_even_when_caught(
        self, ledger_db: LandscapeDB, graph: PayloadBinding, suppress_admission: None
    ) -> None:
        from elspeth.core.payload_ledger.issuance import open_epoch_on

        plan = _drive(ledger_db, graph, _start(ledger_db, graph))
        with ledger_db.write_connection() as conn:
            epoch = open_epoch_on(conn, graph, epoch_id="epoch", executor_id="executor", storage="local")
            with pytest.raises(closure.PayloadClosureError, match="lost its revision"):
                closure.admit_closure_on(conn, graph, plan, epoch=epoch)
        with ledger_db.write_connection() as conn:
            assert closure.pending_closures_on(conn, graph) == (plan,)
            assert conn.execute(select(reservations)).first() is None
            assert set(conn.scalars(select(members.c.state))) == {"VERIFIED"}
            assert set(conn.scalars(select(digests.c.state))) == {"ACTIVE"}

    def test_unsettled_publication_cannot_use_a_completed_retirement(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        plan = _start(ledger_db, graph)
        with ledger_db.write_connection() as conn:
            # Drop a nonseed from the DUE index while its retired references remain outstanding.
            conn.execute(due.update().where(due.c.sha256 == Y).values(work_id=plan.work_id, revision=2))
            conn.execute(due.update().where(due.c.sha256 == Y).values(state="DONE", revision=3))
        plan = _drive(ledger_db, graph, plan)
        assert plan.state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            assert conn.scalar(select(quarantine.c.sha256)) == Y
            assert conn.execute(select(reservations)).first() is None
            assert set(conn.scalars(select(digests.c.state))) == {"ACTIVE"}


class TestSQLiteClosure(ClosureCases):
    """File-backed SQLite closure decisions."""
