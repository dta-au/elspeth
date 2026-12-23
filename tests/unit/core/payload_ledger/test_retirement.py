"""D19 logical retirement under a terminal seat without any storage effects."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadLedgerError, PayloadRunMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import run_coordination_table
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.authority import retire_staging_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.retirement import (
    RetirementCandidate,
    RetirementReceipt,
    matches_retirement_on,
    retire_on,
    retirement_page_on,
)
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN, _header, _reserve, _seal, _seat
from tests.unit.core.payload_ledger.test_publication import _Writer

X = "1" * 64
Y = "2" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _writer(db: LandscapeDB, tmp_path: Path, run_id: str = "run") -> _Writer:
    admission = _reserve(db, tmp_path, run_id=run_id)
    coordinator = RunCoordinationRepository(db.engine)
    with db.write_connection() as conn, admit_run_on(conn, run_id=run_id, admission=admission, permit=None) as result:
        _header(conn, result, permit=None, run_id=run_id)
        token = _seat(conn, coordinator, run_id=run_id)
    with fenced_leader_transaction(db.engine, token=token, window_seconds=80, verb="publish") as conn:
        active = resolve_run_authority_on(conn, admission.binding, token=token)
    return _Writer(db, admission.binding, active)


def _finish(writer: _Writer, *, grade: Grade | None = Grade.REPLAY_REPRODUCIBLE, status: RunStatus = RunStatus.COMPLETED) -> datetime:
    token = writer.authority.token
    assert token is not None
    with writer.transaction() as conn:
        now = read_landscape_decision_time(conn)
        completed = now - timedelta(days=2)
        conn.execute(
            runs.update()
            .where(runs.c.run_id == token.run_id)
            .values(status=status, started_at=completed - timedelta(seconds=1), completed_at=completed, reproducibility_grade=grade)
        )
    RunCoordinationRepository(writer.db.engine).release_seat(token=token)
    return now - timedelta(days=1)


@contextmanager
def _terminal_token(db: LandscapeDB, candidate: RetirementCandidate) -> Iterator[CoordinationToken]:
    assert candidate.status is not None
    coordinator = RunCoordinationRepository(db.engine)
    run_id = candidate.holder.holder_id
    token = coordinator.acquire_reconciliation_leadership(
        run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=80, expected_status=candidate.status
    )
    try:
        yield token
    finally:
        coordinator.release_seat(token=token)


def _retire(writer: _Writer, candidate: RetirementCandidate, *, retirement_id: str = "decision") -> RetirementReceipt:
    with _terminal_token(writer.db, candidate) as token:
        transaction = partial(fenced_leader_transaction, writer.db.engine, token=token, window_seconds=80, verb="retire")
        with durable_transaction(writer.db, transaction=transaction, confirm=lambda c: matches_retirement_on(c, receipt)) as conn:
            receipt = retire_on(conn, writer.binding, candidate, token=token, actor_id="planner", retirement_id=retirement_id)
    return receipt


def _retired_stage(db: LandscapeDB, tmp_path: Path, *, cancelled: bool = False) -> RunPayloadAdmission:
    stage = _reserve(db, tmp_path, permit=_PERMIT if cancelled else None)
    _seal(db, stage, "1")
    if cancelled:
        request = replace(stage, mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
        with db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as result:
            _header(conn, result)
            conn.execute(run_coordination_table.insert().values(run_id=_RUN, leader_epoch=1, updated_at=read_landscape_decision_time(conn)))
    else:
        with db.write_connection() as conn:
            retire_staging_on(conn, stage.binding, stage.staging, retirement_id="staging-closed")
    return stage


@dataclass(frozen=True)
class GuardMutations:
    """DDL only for fault injection inside a rolled-back test savepoint."""

    claim: str
    acquisition: str
    attempt: str
    delete_claim: str


@pytest.fixture
def guards() -> GuardMutations:
    return GuardMutations(
        claim="DROP TRIGGER trg_payload_claims_update",
        acquisition="DROP TRIGGER trg_payload_acquisitions_update",
        attempt="DROP TRIGGER trg_payload_attempts_update",
        delete_claim="DROP TRIGGER trg_payload_claims_delete",
    )


@pytest.fixture
def skip_last_acquisition(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_acquisition BEFORE UPDATE OF protection_ended_by ON payload_acquisitions "
            "WHEN NEW.protection_ended_by='lost' AND OLD.attempt_id=(SELECT MAX(attempt_id) FROM payload_acquisitions) "
            "BEGIN SELECT RAISE(IGNORE); END"
        )


@pytest.fixture
def skip_association(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_association BEFORE UPDATE OF retirement_id ON payload_associations "
            "WHEN NEW.field_name='field-105' BEGIN SELECT RAISE(IGNORE); END"
        )


class RetirementCases:
    @pytest.fixture
    def writer(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Writer:
        return _writer(ledger_db, tmp_path)

    @pytest.mark.parametrize("critical_first", [True, False])
    def test_retirement_marks_and_clamps_exact_owner_digest(self, writer: _Writer, critical_first: bool) -> None:
        seal = writer.seal(X, Y)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("x", X, critical_first), PayloadAssociation("y", Y, False)))
            writer.publish(
                conn,
                (seal,),
                (PayloadAssociation("other-x", X, not critical_first), PayloadAssociation("other-y", Y, False)),
                operation="second",
                publication_id="other",
            )
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (x,) = retirement_page_on(conn, writer.binding, cutoff=cutoff, limit=1)
            (y,) = retirement_page_on(conn, writer.binding, cutoff=cutoff, after=x.cursor, limit=1)
            assert (x.sha256, y.sha256) == (X, Y)
        first = _retire(writer, x)
        with writer.db.read_only_connection() as conn:
            mark, grade = conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one()
            assert mark is not None
            assert grade == Grade.ATTRIBUTABLE_ONLY
            assert first.critical
            assert conn.execute(select(receipts.c.retirement_id, receipts.c.state)).one() == ("decision", "DUE")
            for table in (claims, obligations, associations):
                assert set(conn.execute(select(table.c.sha256, table.c.retirement_id))) == {(X, "decision"), (Y, None)}
            for table in (claims, acquisitions):
                assert set(conn.execute(select(table.c.sha256, table.c.protection_ended_by))) == {(X, "decision"), (Y, None)}
            assert set(conn.execute(select(digests.c.sha256, digests.c.protection_hint))) == {(X, 0), (Y, 1)}
        with writer.db.write_connection() as conn:
            assert retirement_page_on(conn, writer.binding, cutoff=cutoff) == (y,)
        second = _retire(writer, y, retirement_id="next")
        with writer.db.read_only_connection() as conn:
            assert not second.critical
            assert conn.scalar(select(runs.c.payloads_purged_at)) == mark
            assert matches_retirement_on(conn, first)
            assert not matches_retirement_on(conn, replace(first, decision_hash="a" * 64))

    def test_missing_live_share_claim_blocks_derived_pin(self, ledger_db: LandscapeDB, tmp_path: Path, guards: GuardMutations) -> None:
        from tests.unit.core.payload_ledger.test_pins import make_share

        share = make_share(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            grant = share.activate(conn).grant
            member = share.sealed.members[0]
            conn.execute(
                receipts.insert().values(
                    retirement_id="inconsistent",
                    namespace=grant.namespace,
                    kind=grant.holder.kind,
                    holder_id=grant.holder.holder_id,
                    generation=grant.holder.generation,
                    sha256=member.sha256,
                    incarnation=member.incarnation,
                    critical=True,
                    decision_hash="a" * 64,
                    state="DUE",
                    revision=1,
                    retired_at=read_landscape_decision_time(conn),
                )
            )
            change = claims.update().where(claims.c.sha256 == member.sha256)
            with pytest.raises(IntegrityError, match="payload_claims transition refused"), conn.begin_nested():
                conn.execute(change.values(retirement_id="inconsistent", protection_ended_by="inconsistent"))
            # The pin reader must also refuse a one-sided historical row. Make
            # only this mutation in a savepoint on the disposable test store.
            with conn.begin_nested() as mutation:
                conn.exec_driver_sql(guards.claim)
                assert conn.execute(change.values(retirement_id="inconsistent")).rowcount == 1
                with pytest.raises(PayloadLedgerError):
                    share.issue(conn, grant)
                mutation.rollback()
            share.issue(conn, grant)

    @pytest.mark.parametrize(
        ("grade", "critical", "expected"),
        [
            (None, True, None),
            (Grade.FULL_REPRODUCIBLE, True, Grade.FULL_REPRODUCIBLE),
            (Grade.ATTRIBUTABLE_ONLY, True, Grade.ATTRIBUTABLE_ONLY),
            (Grade.REPLAY_REPRODUCIBLE, False, Grade.REPLAY_REPRODUCIBLE),
        ],
    )
    def test_preserved_grades_still_receive_the_mark(
        self, writer: _Writer, grade: Grade | None, critical: bool, expected: Grade | None
    ) -> None:
        seal = writer.seal(X)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("x", X, critical),))
        cutoff = _finish(writer, grade=grade)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        _retire(writer, candidate)
        with writer.db.read_only_connection() as conn:
            assert conn.scalar(select(runs.c.payloads_purged_at)) is not None
            assert conn.scalar(select(runs.c.reproducibility_grade)) == expected

    def test_repeated_claims_retire_without_dropping_other_runs(self, writer: _Writer, tmp_path: Path) -> None:
        other = _writer(writer.db, tmp_path, "other")
        first = writer.seal(X)
        writer.seal(X)
        other.seal(X)
        with writer.transaction() as conn:
            writer.publish(conn, (first,), (PayloadAssociation("x", X, True),))
        cutoff = _finish(writer, status=RunStatus.FAILED)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        _retire(writer, candidate)
        with writer.db.read_only_connection() as conn:
            assert sorted(conn.execute(select(claims.c.holder_id, claims.c.retirement_id))) == [
                ("other", None),
                ("run", "decision"),
                ("run", "decision"),
            ]
            assert conn.scalar(select(runs.c.payloads_purged_at).where(runs.c.run_id == "other")) is None
            assert conn.scalar(select(digests.c.protection_hint)) == 1

    def test_grant_waits_for_pin_and_retains_accepted_import(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.pins import close_grant_on, matches_import_on, release_pin_on
        from tests.unit.core.payload_ledger.test_pins import _accept, make_share

        share = make_share(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            grant = share.activate(conn).grant
            pin = share.issue(conn, grant)
            receipt = _accept(conn, share, grant, pin)
            close_grant_on(conn, share.binding, grant, retirement_id="closed")
        with ledger_db.write_connection() as conn:
            cutoff = read_landscape_decision_time(conn)
            assert retirement_page_on(conn, share.binding, cutoff=cutoff) == ()
            release_pin_on(conn, share.binding, pin)
            x, y = retirement_page_on(conn, share.binding, cutoff=cutoff)
        with ledger_db.write_connection() as conn:
            first = retire_on(conn, share.binding, x, actor_id="planner", retirement_id="x")
            assert retire_on(conn, share.binding, x, actor_id="planner", retirement_id="x") == first
            with pytest.raises(PayloadLedgerError):
                retire_on(conn, share.binding, x, actor_id="other", retirement_id="x")
            with pytest.raises(PayloadLedgerError):
                retire_on(conn, share.binding, y, actor_id="planner", retirement_id="x")
        with ledger_db.read_only_connection() as conn:
            assert matches_retirement_on(conn, first)
            assert matches_import_on(conn, receipt)
            assert set(conn.execute(select(digests.c.sha256, digests.c.protection_hint))) == {(x.sha256, 0), (y.sha256, 1)}

    @pytest.mark.parametrize("cancelled", [False, True])
    def test_retired_staging_never_marks_an_unpromoted_header(self, ledger_db: LandscapeDB, tmp_path: Path, cancelled: bool) -> None:
        stage = _retired_stage(ledger_db, tmp_path, cancelled=cancelled)
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, stage.binding, cutoff=read_landscape_decision_time(conn))
            receipt = retire_on(conn, stage.binding, candidate, actor_id="planner", retirement_id="stage")
        with ledger_db.read_only_connection() as conn:
            assert matches_retirement_on(conn, receipt)
            assert conn.scalar(select(digests.c.protection_hint)) == 0
            assert conn.scalar(select(claims.c.retirement_id)) == "stage"
            prior = conn.execute(select(attempts.c.disposition_id)).scalar_one()
            assert prior is not None and prior != "stage"
            for table in (claims, acquisitions):
                assert conn.execute(select(table.c.protection_ended_by)).scalar_one() == prior
            expected = [(RunStatus.INTERRUPTED, None)] if cancelled else []
            assert conn.execute(select(runs.c.status, runs.c.payloads_purged_at)).all() == expected

    @pytest.mark.parametrize("mutant", ["grade", "mark", "hash", "evidence", "critical", "completion"])
    def test_due_requires_matching_decision_and_current_mark(self, writer: _Writer, mutant: str) -> None:
        from elspeth.core.payload_ledger.retirement import matches_retirement_decision_on

        seal = writer.seal(X)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("x", X, True),))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        # Capture a correct decision, then roll it back. Seed the inconsistent
        # records directly on fresh rows, retaining normal immutability rules.
        with (
            _terminal_token(writer.db, candidate) as token,
            pytest.raises(LookupError, match="rollback"),
            fenced_leader_transaction(writer.db.engine, token=token, window_seconds=80, verb="retire") as conn,
        ):
            receipt = retire_on(conn, writer.binding, candidate, actor_id="planner", retirement_id="decision", token=token)
            assert matches_retirement_decision_on(conn, writer.binding, retirement_id=receipt.retirement_id)
            assert not matches_retirement_decision_on(conn, writer.binding, retirement_id="unknown")
            decision = dict(conn.execute(select(receipts)).mappings().one())
            event_id = stable_hash(("retirement", receipt.retirement_id))
            audit = dict(conn.execute(select(events).where(events.c.event_id == event_id)).mappings().one())
            raise LookupError("rollback")
        with writer.db.write_connection() as conn:
            if mutant == "hash":
                decision["decision_hash"] = "e" * 64
            if mutant == "evidence":
                audit["evidence_json"] = "{}"
            if mutant == "critical":
                decision["critical"] = False
            if mutant == "completion":
                assert candidate.completed_at is not None
                conn.execute(runs.update().values(completed_at=candidate.completed_at + timedelta(seconds=1)))
            conn.execute(
                runs.update().values(
                    payloads_purged_at=None if mutant == "mark" else receipt.retired_at,
                    reproducibility_grade=Grade.REPLAY_REPRODUCIBLE if mutant == "grade" else Grade.ATTRIBUTABLE_ONLY,
                )
            )
            conn.execute(receipts.insert().values(decision))
            conn.execute(events.insert().values(audit))
            assert not matches_retirement_decision_on(conn, writer.binding, retirement_id=receipt.retirement_id)
            assert not matches_retirement_on(conn, receipt)

    def test_missing_field_rolls_back_while_caller_commits(self, writer: _Writer, skip_association: None) -> None:
        from sqlalchemy import Connection, Update, event
        from sqlalchemy.engine.interfaces import ExecutionContext

        seal = writer.seal(X)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), tuple(PayloadAssociation(f"field-{i:03}", X, i == 105) for i in range(106)))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        changes: list[int] = []
        with (
            _terminal_token(writer.db, candidate) as token,
            fenced_leader_transaction(writer.db.engine, token=token, window_seconds=80, verb="retire") as conn,
            pytest.raises(PayloadLedgerError, match="Incomplete retirement projection"),
        ):

            @event.listens_for(conn, "after_cursor_execute")
            def observe(
                connection: Connection, cursor: object, statement: str, parameters: object, context: ExecutionContext, many: bool
            ) -> None:
                operation = context.invoked_statement
                if isinstance(operation, Update) and operation.table is associations:
                    changes.append(context.cursor.rowcount)

            retire_on(conn, writer.binding, candidate, token=token, retirement_id="lost", actor_id="planner")
        assert changes == [100, 5]
        with writer.db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one() == (None, Grade.REPLAY_REPRODUCIBLE)
            assert conn.scalar(select(receipts.c.retirement_id)) is None
            assert conn.scalar(select(events.c.event_id).where(events.c.operation_id == "lost")) is None
            for table in (claims, obligations, associations):
                assert set(conn.scalars(select(table.c.retirement_id))) == {None}
            assert conn.scalar(select(digests.c.protection_hint)) == 1

    def test_partial_source_endpoints_retain_direction_and_settlement(self, writer: _Writer) -> None:
        from elspeth.core.payload_ledger.publication import SourceLoadDeclaration
        from tests.unit.core.payload_ledger.test_publication import CHILD, INPUT, METADATA, _source_fields

        seal = writer.seal(CHILD, METADATA, INPUT)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), _source_fields(), source=SourceLoadDeclaration(METADATA, CHILD, INPUT))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            child, metadata, source = retirement_page_on(conn, writer.binding, cutoff=cutoff)
            assert (child.sha256, metadata.sha256, source.sha256) == (CHILD, METADATA, INPUT)
        first = _retire(writer, child, retirement_id="child")
        with writer.db.write_connection() as conn:
            assert conn.scalars(select(edges.c.retirement_id)).all() == [None, None]
            second = retire_on(conn, writer.binding, metadata, retirement_id="metadata", actor_id="planner")
        with writer.db.read_only_connection() as conn:
            assert conn.scalars(select(edges.c.retirement_id)).all() == ["metadata", "metadata"]
            assert conn.scalars(select(edges.c.settled_by)).all() == [None, None]
            assert matches_retirement_on(conn, first)
            assert matches_retirement_on(conn, second)

    def test_fixed_cutoff_stale_nomination_and_missing_fence_refuse(self, writer: _Writer) -> None:
        writer.seal(X)
        cutoff = _finish(writer, status=RunStatus.COMPLETED_WITH_FAILURES)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
            assert candidate.completed_at is not None
            assert retirement_page_on(conn, writer.binding, cutoff=candidate.completed_at) == ()
            with pytest.raises(PayloadLedgerError):
                retirement_page_on(conn, writer.binding, cutoff=cutoff + timedelta(days=3))
            with pytest.raises(PayloadLedgerError):
                retirement_page_on(conn, writer.binding, cutoff=cutoff, limit=101)
            with pytest.raises(PayloadLedgerError):
                retire_on(conn, writer.binding, candidate, actor_id="planner", retirement_id="unfenced")
            conn.execute(runs.update().values(completed_at=cutoff))
        with pytest.raises(PayloadLedgerError):
            _retire(writer, candidate)
        with writer.db.read_only_connection() as conn:
            assert conn.scalar(select(receipts.c.retirement_id)) is None
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None

    def test_later_critical_member_needs_a_new_seat_to_clamp_but_preserves_first_mark(self, writer: _Writer) -> None:
        seal = writer.seal(X, Y)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("x", X, False), PayloadAssociation("y", Y, True)))
        cutoff = _finish(writer, status=RunStatus.EMPTY)
        with writer.db.write_connection() as conn:
            x, y = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        first = _retire(writer, x, retirement_id="noncritical")
        with writer.db.write_connection() as conn:
            mark, grade = conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one()
            assert mark is not None and grade == Grade.REPLAY_REPRODUCIBLE
            with pytest.raises(PayloadLedgerError, match="terminal seat"):
                retire_on(conn, writer.binding, y, actor_id="planner", retirement_id="critical")
        second = _retire(writer, y, retirement_id="critical")
        with writer.db.read_only_connection() as conn:
            assert conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one() == (mark, Grade.ATTRIBUTABLE_ONLY)
            assert matches_retirement_on(conn, first)
            assert matches_retirement_on(conn, second)

    def test_unreleased_pin_rechecked_across_all_source_members_even_past_deadline(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.contracts.payload_identity import PinMember
        from elspeth.core.payload_ledger import pins
        from tests.helpers import payload_pins

        seal = writer.seal(X, Y)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("x", X, False), PayloadAssociation("y", Y, True)))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            x, y = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        with writer.db.write_connection() as conn, monkeypatch.context() as clock:
            for module in (pins, payload_pins):
                clock.setattr(module, "read_landscape_decision_time", lambda c: cutoff)
            pin = payload_pins.issue_source_pin_on(
                conn,
                writer.binding,
                source=y.holder,
                members=(PinMember(y.sha256, y.incarnation, seal.attempt_id),),
                owner_id="reader",
                pin_id="pin",
                duration=timedelta(seconds=5),
            )
            assert read_landscape_decision_time(conn) > pin.expires_at
        with writer.db.write_connection() as conn:
            assert retirement_page_on(conn, writer.binding, cutoff=cutoff) == ()
        with pytest.raises(PayloadLedgerError):
            _retire(writer, x)
        with writer.db.read_only_connection() as conn:
            assert conn.scalar(select(receipts.c.retirement_id)) is None
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None

    @pytest.mark.parametrize("published_critical", [True, False])
    def test_physical_source_reference_requires_corresponding_grade_evidence(self, writer: _Writer, published_critical: bool) -> None:
        from elspeth.contracts import Determinism, NodeType
        from elspeth.contracts.schema import SchemaConfig
        from elspeth.core.landscape.schema import rows_table
        from tests.fixtures.landscape import make_factory

        token = writer.authority.token
        assert token is not None
        make_factory(writer.db).data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source",
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            determinism=Determinism.IO_READ,
            coordination_token=token,
        )
        seal = writer.seal(X)
        with writer.transaction() as conn:
            writer.publish(conn, (seal,), (PayloadAssociation("source_data_ref", X, published_critical),))
            conn.execute(
                rows_table.insert().values(
                    run_id=token.run_id,
                    row_id="load",
                    source_node_id="source",
                    row_index=0,
                    source_row_index=0,
                    ingest_sequence=0,
                    source_data_hash=X,
                    source_data_ref=X,
                    created_at=read_landscape_decision_time(conn),
                )
            )
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        if published_critical:
            receipt = _retire(writer, candidate)
            with writer.db.read_only_connection() as conn:
                assert receipt.critical
                assert conn.scalar(select(runs.c.reproducibility_grade)) == Grade.ATTRIBUTABLE_ONLY
        else:
            with pytest.raises(PayloadLedgerError, match="replay-critical"):
                _retire(writer, candidate)
            with writer.db.read_only_connection() as conn:
                assert conn.scalar(select(receipts.c.retirement_id)) is None
                assert conn.scalar(select(runs.c.payloads_purged_at)) is None

    def test_retirement_seek_checks_namespace_even_for_identical_digests(self, writer: _Writer) -> None:
        from elspeth.contracts.payload_identity import PayloadHolderKind
        from elspeth.core.payload_ledger.authority import reserve_holder_on
        from elspeth.core.payload_ledger.provisioning import provision_share_root
        from tests.unit.core.payload_ledger import test_pins

        shares = provision_share_root(writer.db, writer.binding)
        with writer.db.write_connection() as conn:
            stage = reserve_holder_on(
                conn,
                shares,
                kind=PayloadHolderKind.SHARE,
                holder_id="share",
                owner_id="issuer",
                request_id="share-request",
                expires_at=read_landscape_decision_time(conn) + timedelta(minutes=5),
            )
        sealed = test_pins._seal(writer.db, shares, stage)
        digest = sealed.members[0].sha256
        writer.seal(digest)
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            retire_staging_on(conn, shares, stage, retirement_id="closed")
            (parent,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
            assert (parent.holder.kind, parent.sha256) == (PayloadHolderKind.RUN, digest)
            children = retirement_page_on(conn, shares, cutoff=cutoff)
            assert [(child.holder.kind, child.sha256) for child in children] == [
                (PayloadHolderKind.SHARE, member.sha256) for member in sealed.members
            ]

    def test_sealed_and_pending_claims_cannot_be_split(self, writer: _Writer) -> None:
        from elspeth.contracts.payload_admission import ClaimRequest
        from elspeth.core.payload_ledger.attempts import claim_on

        writer.seal(X)
        with writer.transaction() as conn:
            claim_on(conn, writer.binding, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            assert retirement_page_on(conn, writer.binding, cutoff=cutoff) == ()
            assert conn.scalars(select(claims.c.retirement_id)).all() == [None, None]

    def test_reused_reservation_digest_retires_independently_by_generation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.contracts.payload_identity import PayloadHolderKind
        from elspeth.core.payload_ledger.authority import reserve_holder_on

        original = _retired_stage(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            cutoff = read_landscape_decision_time(conn)
            (first,) = retirement_page_on(conn, original.binding, cutoff=cutoff)
        with ledger_db.write_connection() as conn:
            new = reserve_holder_on(
                conn,
                original.binding,
                kind=PayloadHolderKind.RUN,
                holder_id=_RUN,
                owner_id="next-owner",
                request_id="new",
                expires_at=cutoff + timedelta(minutes=10),
            )
        _seal(ledger_db, replace(original, staging=new, request_id="new"), "1")
        with ledger_db.write_connection() as conn:
            one = retire_on(conn, original.binding, first, retirement_id="first", actor_id="planner")
            assert conn.scalar(select(digests.c.protection_hint)) == 1
            assert sorted(conn.execute(select(claims.c.generation, claims.c.retirement_id))) == [(1, "first"), (2, None)]
        with ledger_db.write_connection() as conn:
            retire_staging_on(conn, original.binding, new, retirement_id="staging-next")
        with ledger_db.write_connection() as conn:
            (second,) = retirement_page_on(conn, original.binding, cutoff=cutoff)
            assert second.holder.generation == 2
            assert second.sha256 == first.sha256 == X and first.incarnation == second.incarnation
            with pytest.raises(PayloadLedgerError):
                retire_on(conn, original.binding, second, retirement_id="first", actor_id="planner")
            two = retire_on(conn, original.binding, second, retirement_id="second", actor_id="planner")
        with ledger_db.read_only_connection() as conn:
            assert matches_retirement_on(conn, one)
            assert matches_retirement_on(conn, two)
            assert sorted(conn.execute(select(receipts.c.generation, receipts.c.retirement_id))) == [(1, "first"), (2, "second")]
            assert conn.scalar(select(digests.c.protection_hint)) == 0

    @pytest.mark.parametrize("omit_last", [False, True])
    def test_paged_protection_ends_are_atomic(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, skip_last_acquisition: None, omit_last: bool
    ) -> None:
        from sqlalchemy import Connection, Update, event
        from sqlalchemy.engine.interfaces import ExecutionContext

        from elspeth.core.payload_ledger import retirement

        seals = [writer.seal(X) for _ in range(3)]
        with writer.transaction() as conn:
            writer.publish(conn, (seals[0],), (PayloadAssociation("x", X, True),))
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        monkeypatch.setattr(retirement, "_PAGE", 2)
        changes: dict[str, list[int]] = {claims.name: [], acquisitions.name: []}
        with (
            _terminal_token(writer.db, candidate) as token,
            fenced_leader_transaction(writer.db.engine, token=token, window_seconds=80, verb="retire") as conn,
        ):

            @event.listens_for(conn, "after_cursor_execute")
            def observe(
                connection: Connection, cursor: object, statement: str, parameters: object, context: ExecutionContext, many: bool
            ) -> None:
                operation = context.invoked_statement
                if isinstance(operation, Update) and operation.table.name in changes:
                    changes[operation.table.name].append(context.cursor.rowcount)

            if omit_last:
                with pytest.raises(PayloadLedgerError, match="Incomplete retirement projection"):
                    retire_on(conn, writer.binding, candidate, token=token, retirement_id="lost", actor_id="planner")
            else:
                receipt = retire_on(conn, writer.binding, candidate, token=token, retirement_id="complete", actor_id="planner")
        assert changes[claims.name] == [2, 1]
        assert changes[acquisitions.name] == [2, 0 if omit_last else 1]
        with writer.db.read_only_connection() as conn:
            expected = None if omit_last else "complete"
            for table in (claims, acquisitions):
                assert set(conn.execute(select(table.c.attempt_id, table.c.protection_ended_by))) == {
                    (seal.attempt_id, expected) for seal in seals
                }
            for table in (claims, obligations, associations):
                assert set(conn.scalars(select(table.c.retirement_id))) == {expected}
            assert conn.scalar(select(receipts.c.retirement_id)) == expected
            assert conn.scalar(select(events.c.event_id).where(events.c.operation_id == "lost")) is None
            assert conn.scalar(select(digests.c.protection_hint)) == int(omit_last)
            if omit_last:
                assert conn.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one() == (
                    None,
                    Grade.REPLAY_REPRODUCIBLE,
                )
            else:
                assert matches_retirement_on(conn, receipt)
                assert conn.scalar(select(runs.c.reproducibility_grade)) == Grade.ATTRIBUTABLE_ONLY

    def test_earlier_attempt_ends_survive_mixed_retirement_and_reap(self, writer: _Writer, guards: GuardMutations) -> None:
        from elspeth.contracts.payload_admission import ClaimRequest
        from elspeth.core.payload_ledger.attempts import abort_on, claim_on, reap_on

        live = writer.seal(X, Y)
        ends = {(live.attempt_id, X, "decision"), (live.attempt_id, Y, None)}
        with writer.transaction() as conn:
            for disposition in ("reaped", "aborted"):
                pending = claim_on(conn, writer.binding, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest(X, True),))
                abort_on(conn, writer.binding, pending, disposition_id=disposition)
                ends.add((pending.attempt_id, X, disposition))
                if disposition == "reaped":
                    reap_on(conn, writer.binding, attempt_id=pending.attempt_id)
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            x, y = retirement_page_on(conn, writer.binding, cutoff=cutoff)
            assert (x.sha256, y.sha256) == (X, Y)
        receipt = _retire(writer, x)
        with writer.db.write_connection() as conn:
            assert matches_retirement_on(conn, receipt)
            with conn.begin_nested() as mutation:
                for ddl in (guards.claim, guards.acquisition, guards.attempt):
                    conn.exec_driver_sql(ddl)
                attempt_id = pending.attempt_id
                assert (
                    conn.execute(attempts.update().where(attempts.c.attempt_id == attempt_id).values(disposition_id="different")).rowcount
                    == 1
                )
                assert (
                    conn.execute(claims.update().where(claims.c.attempt_id == attempt_id).values(protection_ended_by="different")).rowcount
                    == 1
                )
                assert (
                    conn.execute(
                        acquisitions.update().where(acquisitions.c.attempt_id == attempt_id).values(protection_ended_by="different")
                    ).rowcount
                    == 1
                )
                assert not matches_retirement_on(conn, receipt)
                mutation.rollback()
            reap_on(conn, writer.binding, attempt_id=pending.attempt_id)
            assert retire_on(conn, writer.binding, x, retirement_id="decision", actor_id="planner") == receipt
            assert matches_retirement_on(conn, receipt)
            assert retirement_page_on(conn, writer.binding, cutoff=cutoff) == (y,)
            for table in (claims, acquisitions):
                assert set(conn.execute(select(table.c.attempt_id, table.c.sha256, table.c.protection_ended_by))) == ends
            assert set(conn.execute(select(claims.c.attempt_id, claims.c.sha256, claims.c.retirement_id))) == {
                (attempt_id, key, "decision" if key == X else None) for attempt_id, key, _ in ends
            }
            assert set(conn.execute(select(digests.c.sha256, digests.c.protection_hint))) == {(X, 0), (Y, 1)}

    def test_prior_ends_must_name_the_attempt_disposition(self, ledger_db: LandscapeDB, tmp_path: Path, guards: GuardMutations) -> None:
        stage = _retired_stage(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, stage.binding, cutoff=read_landscape_decision_time(conn))
            with conn.begin_nested() as mutation:
                conn.exec_driver_sql(guards.claim)
                conn.exec_driver_sql(guards.acquisition)
                assert conn.execute(claims.update().values(protection_ended_by="wrong-parent")).rowcount == 1
                assert conn.execute(acquisitions.update().values(protection_ended_by="wrong-parent")).rowcount == 1
                with pytest.raises(PayloadLedgerError, match="protection"):
                    retire_on(conn, stage.binding, candidate, actor_id="planner", retirement_id="stage")
                assert conn.scalar(select(receipts.c.retirement_id)) is None
                assert conn.scalar(select(claims.c.retirement_id)) is None
                mutation.rollback()

    @pytest.mark.parametrize(("claim_end", "acquisition_end"), [("decision", None), (None, "decision"), (None, None), ("other", "other")])
    def test_readback_and_retry_reject_incomplete_or_wrong_ends(
        self, writer: _Writer, guards: GuardMutations, claim_end: str | None, acquisition_end: str | None
    ) -> None:
        writer.seal(X)
        cutoff = _finish(writer)
        with writer.db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        receipt = _retire(writer, candidate)
        with writer.db.write_connection() as conn:
            with conn.begin_nested() as mutation:
                conn.exec_driver_sql(guards.claim)
                conn.exec_driver_sql(guards.acquisition)
                assert conn.execute(claims.update().values(protection_ended_by=claim_end)).rowcount == 1
                assert conn.execute(acquisitions.update().values(protection_ended_by=acquisition_end)).rowcount == 1
                with pytest.raises(PayloadLedgerError, match="protection"):
                    matches_retirement_on(conn, receipt)
                with pytest.raises(PayloadLedgerError, match="protection"):
                    retire_on(conn, writer.binding, candidate, actor_id="planner", retirement_id="decision")
                mutation.rollback()
            assert matches_retirement_on(conn, receipt)
            assert retire_on(conn, writer.binding, candidate, actor_id="planner", retirement_id="decision") == receipt

    @pytest.mark.parametrize("page_size", [1, 2])
    def test_ended_acquisition_missing_its_claim_aborts_the_entire_member(
        self, ledger_db: LandscapeDB, tmp_path: Path, guards: GuardMutations, monkeypatch: pytest.MonkeyPatch, page_size: int
    ) -> None:
        from elspeth.core.payload_ledger import retirement

        stage = _reserve(ledger_db, tmp_path)
        first = _seal(ledger_db, stage, "1")
        _seal(ledger_db, stage, "1")
        with ledger_db.write_connection() as conn:
            retire_staging_on(conn, stage.binding, stage.staging, retirement_id="closed")
            (candidate,) = retirement_page_on(conn, stage.binding, cutoff=read_landscape_decision_time(conn))
            # Two attempts exercise both the holder and digest search paths.
            monkeypatch.setattr(retirement, "_PAGE", page_size)
            with conn.begin_nested() as mutation:
                conn.exec_driver_sql(guards.delete_claim)
                assert conn.execute(claims.delete().where(claims.c.attempt_id == first.attempt_id)).rowcount == 1
                with pytest.raises(PayloadLedgerError, match="Missing claim protection"):
                    retire_on(conn, stage.binding, candidate, retirement_id="unsafe", actor_id="planner")
                assert conn.scalar(select(receipts.c.retirement_id)) is None
                mutation.rollback()
            receipt = retire_on(conn, stage.binding, candidate, retirement_id="complete", actor_id="planner")
            assert matches_retirement_on(conn, receipt)


class TestRetirementSQLite(RetirementCases):
    """Shared retirement cases on SQLite."""

    @pytest.mark.parametrize("same_run", [True, False], ids=["other-digest", "other-owner"])
    def test_member_projection_ignores_unrelated_attempts(self, ledger_db: LandscapeDB, tmp_path: Path, same_run: bool) -> None:
        from elspeth.contracts.payload_admission import ClaimRequest
        from elspeth.core.payload_ledger.attempts import claim_on
        from elspeth.core.payload_ledger.retirement import _projection
        from tests.unit.core.payload_ledger.test_attempts import _sqlite_work

        def measure(run_id: str, extra: int) -> tuple[int, int]:
            writer = _writer(ledger_db, tmp_path, run_id)
            writer.seal(X)
            other = writer if same_run else _writer(ledger_db, tmp_path, f"{run_id}-other")
            members = (ClaimRequest(Y if same_run else X, True),)
            with other.transaction() as conn:
                for _ in range(extra):
                    claim_on(conn, other.binding, other.authority, attempt_id=uuid4().hex, members=members)
            cutoff = _finish(writer)
            with ledger_db.write_connection() as conn:
                candidate = next(
                    item for item in retirement_page_on(conn, writer.binding, cutoff=cutoff) if item.holder.holder_id == run_id
                )
                assert candidate.sha256 == X
                with _sqlite_work(conn) as work:
                    projection = _projection(conn, candidate, None)
                assert projection.claims == 1
                with _sqlite_work(conn) as scan:
                    run_attempts = conn.scalars(select(attempts.c.attempt_id).where(attempts.c.holder_id.like(f"{run_id}%"))).all()
                assert len(run_attempts) == 1 + extra
            return work.steps, scan.steps

        # Compare growth beyond a full page so both measurements include
        # the same fixed cost of choosing the search direction.
        small, baseline = measure("small", 100)
        large, control = measure("large", 512)
        assert control > 4 * baseline > 0
        assert 0 < large < 2 * small, (small, large)

    def test_retirement_seek_ignores_unrelated_tail(self, writer: _Writer, tmp_path: Path) -> None:
        """A full page and its lookahead must not walk the remaining eligible claims."""
        from tests.unit.core.payload_ledger.test_attempts import _sqlite_work

        keys = tuple(f"{i:064x}" for i in range(16))
        writer.seal(*keys)
        writer.seal(*keys[:3])
        cutoff = _finish(writer)

        def measure() -> tuple[int, int, int]:
            with writer.db.write_connection() as conn:
                with _sqlite_work(conn) as page_work:
                    page = retirement_page_on(conn, writer.binding, cutoff=cutoff, limit=10)
                with _sqlite_work(conn) as next_work:
                    following = retirement_page_on(conn, writer.binding, cutoff=cutoff, after=page[-1].cursor, limit=1)
                assert tuple(candidate.sha256 for candidate in page + following) == keys[:11]
                with _sqlite_work(conn) as scan:
                    count = len(conn.scalars(select(claims.c.attempt_id)).all())
                assert scan.steps >= count
            return page_work.steps, next_work.steps, scan.steps

        small = measure()
        tail = _writer(writer.db, tmp_path, "tail")
        tail.seal(*(f"{i:064x}" for i in range(256)))
        cutoff = _finish(tail)
        large = measure()
        assert large[2] > 5 * small[2] > 0
        assert 0 < large[0] < 2 * small[0], (small, large)
        assert 0 < large[1] < 2 * small[1], (small, large)
