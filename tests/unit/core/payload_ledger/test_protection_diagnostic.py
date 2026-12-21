"""Bounded protection evidence captured at the closure decision under arbitration."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.payload_ledger import protection
from elspeth.core.payload_ledger.attempts import abort_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.closure import begin_reconcile_on
from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError, matches_discrepancy_on, record_discrepancy_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.issuance import open_epoch_on
from elspeth.core.payload_ledger.protection import (
    ProtectionMismatch,
    ProtectionState,
    diagnose_protection_on,
    inspect_protection_on,
    quarantine_on,
)
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.test_attempts import _Ledger
from tests.unit.core.payload_ledger.test_closure import ClosureCases, X, Y, _drive, _start


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _ledger(db: LandscapeDB, tmp_path: Path, *, kind: PayloadHolderKind = PayloadHolderKind.RUN) -> _Ledger:
    binding = provision_payload_root(db, tmp_path / "payloads")
    with db.write_connection() as conn:
        authority = reserve_holder_on(
            conn,
            binding,
            kind=kind,
            holder_id="holder",
            owner_id="worker",
            request_id="request",
            expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
        )
    return _Ledger(db, binding, authority)


def _decide(ledger: _Ledger, *, incarnation: int = 1, reason: str = "closure_protection_inconsistent") -> dict[str, object]:
    with ledger.db.write_connection() as conn:
        assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=incarnation) is ProtectionState.INCONSISTENT
        plan = begin_reconcile_on(conn, ledger.binding, sha256=X, work_id="group", planner_id="planner")
    assert _drive(ledger.db, ledger.binding, plan).state == "WITHDRAWN"
    with ledger.db.connection() as conn:
        event = conn.execute(select(events).join(quarantine, quarantine.c.original_event_id == events.c.event_id)).one()
        assert (event.namespace, event.sha256, event.operation_id, event.actor_id) == (ledger.binding.namespace, X, "group", "planner")
        assert conn.execute(select(reservations)).first() is None
        evidence = json.loads(event.evidence_json)
    assert evidence["reason"] == reason
    assert evidence["incarnation"] == incarnation
    assert evidence["decision"] == "INCONSISTENT"
    assert evidence["group"] == {"work_id": "group", "seed_sha256": X, "seed_incarnation": incarnation}
    witness = evidence["witness"]
    assert isinstance(witness, dict)
    return witness


class DiagnosticCases:
    # Use the same pair of retired source loads as the closure planner tests.
    graph = ClosureCases.graph

    def test_nonseed_mismatch_records_the_member_and_its_distinct_group_seed(self, ledger_db: LandscapeDB, graph: PayloadBinding) -> None:
        plan = _start(ledger_db, graph, X)
        with ledger_db.write_connection() as conn:
            assert inspect_protection_on(conn, graph, sha256=Y, incarnation=1) is ProtectionState.CLEAR
            assert conn.execute(digests.update().where(digests.c.sha256 == Y).values(protection_hint=1)).rowcount == 1
            # The affected key is adjacent but has yet to join the work.
            with pytest.raises(PayloadLedgerError, match="No matching closure work"):
                diagnose_protection_on(conn, graph, sha256=Y, incarnation=1, work_id=plan.work_id)
        assert _drive(ledger_db, graph, plan).state == "WITHDRAWN"
        with ledger_db.connection() as conn:
            event = conn.execute(select(events).join(quarantine, quarantine.c.original_event_id == events.c.event_id)).one()
            assert (event.namespace, event.sha256, event.operation_id, event.actor_id) == (
                graph.namespace,
                Y,
                plan.work_id,
                plan.planner_id,
            )
            assert conn.scalars(select(quarantine.c.sha256)).all() == [Y]
            assert conn.execute(select(reservations)).first() is None
        assert json.loads(event.evidence_json) == {
            "decision": "INCONSISTENT",
            "reason": "closure_protection_inconsistent",
            "incarnation": 1,
            "group": {"work_id": plan.work_id, "seed_sha256": X, "seed_incarnation": 1},
            "witness": {"kind": "false_positive", "source": "digest", "source_id": Y, "expected": 0, "observed": 1},
        }

    @pytest.mark.parametrize("fault", ["false_zero", "false_positive", "missing_claim", "incarnation_skew"])
    def test_distinct_claim_and_hint_failures(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        ledger = _ledger(ledger_db, tmp_path)
        pending = ledger.claim(X)
        if fault == "incarnation_skew":
            ledger.seal(pending)
        reason = "closure_protection_inconsistent"
        incarnation = 1
        source = "acquisition"
        source_id = pending.attempt_id
        expected: str | int
        observed: int | None
        with ledger_db.write_connection() as conn:
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.PROTECTED
            if fault == "false_positive":
                abort_on(conn, ledger.binding, pending, disposition_id="cancel")
                assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.CLEAR
                conn.execute(digests.update().values(protection_hint=1))
                source, source_id = "digest", X
                expected, observed = 0, 1
            elif fault == "false_zero":
                conn.execute(digests.update().values(protection_hint=0))
                expected, observed = 1, 0
            elif fault == "missing_claim":
                # Keep the valid attempt and hint in place. The witness must name
                # the independent acquisition whose claim alone is missing.
                source_id = uuid4().hex
                for table in (attempts, manifest, acquisitions):
                    copy = dict(conn.execute(select(table)).mappings().one())
                    copy["attempt_id"] = source_id
                    if table is acquisitions:
                        copy["temp_id"] = uuid4().hex
                    conn.execute(table.insert().values(copy))
                expected, observed = source_id, None
            else:
                epoch = open_epoch_on(conn, ledger.binding, epoch_id="old", executor_id="old", storage="local")
                conn.execute(digests.update().values(state="DELETING", purge_epoch=epoch.epoch_id))
                conn.execute(digests.update().values(state="DELETED", purge_epoch=None, byte_receipt=None))
                conn.execute(digests.update().values(state="ACTIVE", incarnation=2))
                conn.execute(digests.update().values(byte_receipt="verified"))
                incarnation, expected, observed = 2, 2, 1
                reason = "closure_protection_incarnation_skew"
        assert _decide(ledger, incarnation=incarnation, reason=reason) == {
            "kind": fault,
            "source": source,
            "source_id": source_id,
            "expected": expected,
            "observed": observed,
        }

    def test_orphan_claim_names_the_surviving_side(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = _ledger(ledger_db, tmp_path)
        intact = ledger.claim(X)
        missing = ledger.claim(X)
        with ledger_db.write_connection() as conn:
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.PROTECTED
        # The FK rules out inserting an orphan. Hide one acquisition in the
        # inspection relation while keeping all real claims and the other pair.
        visible = select(acquisitions).where(acquisitions.c.attempt_id != missing.attempt_id).subquery()
        with ledger_db.connection() as conn:
            assert conn.scalars(select(visible.c.attempt_id)).all() == [intact.attempt_id]
        monkeypatch.setattr(protection, "acquisitions", visible)
        assert _decide(ledger) == {
            "kind": "orphan_claim",
            "source": "claim",
            "source_id": missing.attempt_id,
            "expected": missing.attempt_id,
            "observed": None,
        }

    @pytest.mark.parametrize("source", ["pin", "grant", "obligation", "association"])
    def test_projection_identifies_its_exact_missing_dependency(self, ledger_db: LandscapeDB, tmp_path: Path, source: str) -> None:
        ledger = _ledger(ledger_db, tmp_path, kind=PayloadHolderKind.SHARE if source == "grant" else PayloadHolderKind.RUN)
        sealed = ledger.seal(ledger.claim(X))
        holder = sealed.authority.holder
        owner = {
            "namespace": ledger.binding.namespace,
            "kind": holder.kind,
            "holder_id": holder.holder_id,
            "generation": holder.generation,
        }
        expected: dict[str, object] = {"kind": "missing_publication", "source": source, "expected": sealed.attempt_id, "observed": None}
        with ledger_db.write_connection() as conn:
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.PROTECTED
            now = read_landscape_decision_time(conn)
            if source == "pin":
                conn.execute(
                    pins.insert().values(
                        **owner,
                        pin_id="use",
                        owner_id="reader",
                        issued_at=now,
                        expires_at=now + timedelta(minutes=1),
                        member_count=1,
                        manifest_hash="b" * 64,
                    )
                )
                conn.execute(
                    pin_members.insert().values(
                        pin_id="use", namespace=ledger.binding.namespace, sha256=X, incarnation=1, attempt_id=sealed.attempt_id
                    )
                )
                expected["source_id"] = "use"
            elif source == "grant":
                conn.execute(
                    grants.insert().values(
                        **owner, scope="reader", grant_hash="a" * 64, opened_at=now, expires_at=now + timedelta(minutes=2)
                    )
                )
                expected.update(source_id=holder.holder_id, generation=holder.generation)
            else:
                conn.execute(
                    publications.insert().values(
                        **owner,
                        publication_id="pub",
                        operation_id="op",
                        owner_table="rows",
                        owner_key="row",
                        member_count=1,
                        manifest_hash="b" * 64,
                        published_at=now,
                    )
                )
                conn.execute(
                    obligations.insert().values(
                        **owner, publication_id="pub", sha256=X, incarnation=1, attempt_id=sealed.attempt_id, critical=False
                    )
                )
                if source == "obligation":
                    expected.update(source_id="pub", kind="missing_association", expected="pub")
                else:
                    conn.execute(
                        associations.insert().values(
                            namespace=ledger.binding.namespace,
                            publication_id="pub",
                            sha256=X,
                            incarnation=1,
                            field_name="data_ref",
                            critical=True,
                        )
                    )
                    expected.update(source_id="pub", field_name="data_ref", kind="critical", expected=True, observed=False)
        assert _decide(ledger) == expected

    @pytest.mark.parametrize("reason", ["closure_protection_inconsistent", "closure_protection_incarnation_skew"])
    def test_protection_reasons_require_evidence_even_on_direct_insert(self, ledger_db: LandscapeDB, tmp_path: Path, reason: str) -> None:
        ledger = _ledger(ledger_db, tmp_path)
        ledger.claim(X)
        with ledger_db.write_connection() as conn:
            begin_reconcile_on(conn, ledger.binding, sha256=X, work_id="group", planner_id="planner")
            conn.execute(digests.update().values(protection_hint=0))
            diagnostic = diagnose_protection_on(conn, ledger.binding, sha256=X, incarnation=1, work_id="group")
            record = partial(record_discrepancy_on, conn, ledger.binding, sha256=X, incarnation=1, operation_id="group", actor_id="planner")
            with pytest.raises(PayloadDiscrepancyError, match="diagnostic"):
                record(reason=reason)
            with pytest.raises(PayloadDiscrepancyError, match="diagnostic"):
                record(reason="closure_protection_incarnation_skew", diagnostic=diagnostic)
            # The same work and key can have a separate, non-protection contradiction.
            other = record(reason="closure_member_incarnation")
            assert conn.scalars(select(quarantine.c.original_event_id)).all() == [other]
            matches = partial(
                matches_discrepancy_on,
                conn,
                ledger.binding,
                original_event_id=other,
                sha256=X,
                incarnation=1,
                operation_id="group",
                actor_id="planner",
            )
            assert matches(reason="closure_member_incarnation")
            assert not matches(reason=diagnostic.reason, diagnostic=diagnostic)

    def test_durable_readback_distinguishes_witnesses_even_after_repair(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        ledger = _ledger(ledger_db, tmp_path)
        pending = ledger.claim(X)
        reason = "closure_protection_inconsistent"
        with ledger_db.write_connection() as conn:
            begin_reconcile_on(conn, ledger.binding, sha256=X, work_id="group", planner_id="planner")
            conn.execute(digests.update().values(protection_hint=0))
            diagnostic = diagnose_protection_on(conn, ledger.binding, sha256=X, incarnation=1, work_id="group")
        assert diagnostic.witness.source_id == pending.attempt_id
        with durable_transaction(
            ledger_db,
            confirm=lambda conn: matches_discrepancy_on(
                conn,
                ledger.binding,
                original_event_id=original,
                sha256=X,
                incarnation=1,
                operation_id="group",
                reason=reason,
                actor_id="planner",
                diagnostic=diagnostic,
            ),
        ) as conn:
            original = quarantine_on(conn, ledger.binding, sha256=X, incarnation=1, work_id="group", reason=reason, actor_id="planner")
        with ledger_db.write_connection() as conn:
            conn.execute(digests.update().values(protection_hint=1))
            assert inspect_protection_on(conn, ledger.binding, sha256=X, incarnation=1) is ProtectionState.QUARANTINED
            with pytest.raises(PayloadLedgerError, match="No current"):
                quarantine_on(conn, ledger.binding, sha256=X, incarnation=1, work_id="group", reason=reason, actor_id="planner")
            for candidate in (
                None,
                replace(diagnostic, seed_sha256="9" * 64),
                replace(diagnostic, witness=replace(diagnostic.witness, source_id="a" * 32)),
            ):
                assert not matches_discrepancy_on(
                    conn,
                    ledger.binding,
                    original_event_id=original,
                    sha256=X,
                    incarnation=1,
                    operation_id="group",
                    reason=reason,
                    actor_id="planner",
                    diagnostic=candidate,
                )
            assert matches_discrepancy_on(
                conn,
                ledger.binding,
                original_event_id=original,
                sha256=X,
                incarnation=1,
                operation_id="group",
                reason=reason,
                actor_id="planner",
                diagnostic=diagnostic,
            )
            with pytest.raises(PayloadLedgerError):
                record_discrepancy_on(
                    conn,
                    ledger.binding,
                    sha256=X,
                    incarnation=1,
                    operation_id="other",
                    reason=reason,
                    actor_id="planner",
                    diagnostic=diagnostic,
                )
            with pytest.raises(PayloadLedgerError):
                record_discrepancy_on(
                    conn,
                    ledger.binding,
                    sha256="4" * 64,
                    incarnation=1,
                    operation_id="group",
                    reason=reason,
                    actor_id="planner",
                    diagnostic=diagnostic,
                )
            assert conn.scalars(select(quarantine.c.original_event_id)).all() == [original]
        with pytest.raises(FrozenInstanceError):
            diagnostic.witness.source_id = "other"
        with pytest.raises(PayloadLedgerError):
            replace(diagnostic, witness=cast(ProtectionMismatch, {}))
        with pytest.raises(PayloadLedgerError):
            replace(diagnostic.witness, observed=cast(str, ["unexpected"]))
        with pytest.raises(PayloadLedgerError):
            replace(diagnostic.witness, source_id="x" * 65)


class TestSQLiteProtectionDiagnostics(DiagnosticCases):
    """Real file-backed SQLite closure decisions."""
