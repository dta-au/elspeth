"""Discrepancy, repair and manual clearance on the caller's Landscape transaction."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_admission import PendingAttempt, SealedAttempt
from elspeth.contracts.payload_identity import PayloadHolderKind, PayloadLedgerError
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAuditEventKind
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.attempts import abort_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on, retire_staging_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.test_files import DATA, KEY, LOCAL, SHARED, _Root, _verify


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture
def ignore_original(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_original BEFORE INSERT ON payload_quarantine WHEN NEW.sha256 LIKE 'b%' BEGIN SELECT RAISE(IGNORE); END"
        )


@pytest.fixture
def ignore_repair(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_repair BEFORE UPDATE ON payload_quarantine "
            "WHEN NEW.repair_event_id IS NOT NULL BEGIN SELECT RAISE(IGNORE); END"
        )


def _miss(root: _Root, policy: ReopenPolicy = LOCAL) -> tuple[SealedAttempt, PendingAttempt, files.PayloadObservation]:
    initial = root.claim()
    verified = _verify(root, initial)
    with root.db.write_connection() as conn:
        first = seal_on(conn, root.binding, initial, verified=(verified,))
    pending = root.claim()
    root.path.rename(root.path.with_name("unavailable"))
    failure = files.PayloadUnavailableError if policy.shared else files.MissingPayloadError
    with pytest.raises(failure) as error:
        files.verify_member(root.binding, pending, pending.members[0], policy=policy, content=DATA)
    observed = error.value.observation
    assert observed is not None
    return first, pending, observed


def _altered(observed: files.PayloadObservation, **changes: Any) -> files.PayloadObservation:
    """Other facts under the same event ID, which ``replace`` alone would draw anew."""
    with patch.object(files, "uuid4", return_value=UUID(observed.event_id)):
        return replace(observed, **changes)


def _observe(root: _Root, pending: PendingAttempt, observed: files.PayloadObservation) -> None:
    from elspeth.core.payload_ledger.discrepancy import matches_observation_on, observe_on

    with durable_transaction(root.db, confirm=lambda conn: matches_observation_on(conn, root.binding, observed)) as conn:
        assert observe_on(conn, root.binding, pending, observed) == observed.event_id
        abort_on(conn, root.binding, pending, disposition_id="retry")


def _repair(root: _Root, observed: files.PayloadObservation) -> tuple[SealedAttempt, files.VerifiedRepair, str]:
    from elspeth.core.payload_ledger.discrepancy import matches_repair_on, record_repair_on

    fresh = root.claim()
    proof = files.repair_member(
        root.binding, fresh, fresh.members[0], content=DATA, observation=observed, event_id=observed.event_id, policy=LOCAL
    )
    with durable_transaction(root.db, confirm=lambda conn: matches_repair_on(conn, root.binding, observed, sealed, proof=proof)) as conn:
        sealed = seal_on(conn, root.binding, fresh, verified=(proof.verified,))
        repair_id = record_repair_on(conn, root.binding, observed, sealed, proof=proof)
    return sealed, proof, repair_id


class DiscrepancyCases:
    @pytest.fixture
    def root(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Root:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            authority = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id="owner",
                owner_id="worker",
                request_id="reservation",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
        return _Root(ledger_db, binding, authority)

    @pytest.mark.parametrize("absent", [True, False], ids=["absent", "skew"])
    def test_discrepancy_keeps_exact_evidence_without_changing_digest(self, root: _Root, absent: bool) -> None:
        from elspeth.core.payload_ledger.discrepancy import matches_discrepancy_on, record_discrepancy_on

        if not absent:
            root.claim()
        reason = "missing digest" if absent else "incarnation mismatch"
        with root.db.connection() as conn:
            before = conn.execute(select(digests)).all()
        assert len(before) == (0 if absent else 1)
        with durable_transaction(
            root.db,
            confirm=lambda conn: matches_discrepancy_on(
                conn,
                root.binding,
                original_event_id=original,
                sha256=KEY,
                incarnation=7,
                operation_id="work",
                reason=reason,
                actor_id="planner",
            ),
        ) as conn:
            original = record_discrepancy_on(
                conn, root.binding, sha256=KEY, incarnation=7, operation_id="work", reason=reason, actor_id="planner"
            )
        with root.db.connection() as conn:
            assert conn.execute(select(digests)).all() == before
            event = conn.execute(select(events).where(events.c.event_id == original)).one()
            assert (event.event_kind, event.namespace, event.sha256) == ("DISCREPANCY", root.binding.namespace, KEY)
            assert (event.operation_id, event.actor_id) == ("work", "planner")
            assert json.loads(event.evidence_json) == {"incarnation": 7, "reason": reason}
            row = conn.execute(select(quarantine)).one()
            assert row.original_event_id == original
            assert row.repair_event_id is None and row.clearance_event_id is None
            assert not matches_discrepancy_on(
                conn,
                root.binding,
                original_event_id=original,
                sha256=KEY,
                incarnation=1,
                operation_id="work",
                reason=reason,
                actor_id="planner",
            )
            assert not matches_discrepancy_on(
                conn,
                replace(root.binding, root_id="other"),
                original_event_id=original,
                sha256=KEY,
                incarnation=7,
                operation_id="work",
                reason=reason,
                actor_id="planner",
            )

    def test_invalid_inputs_and_read_connections_cannot_record_evidence(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import record_discrepancy_on

        with root.db.connection() as conn, pytest.raises(PayloadLedgerError):
            record_discrepancy_on(conn, root.binding, sha256=KEY, incarnation=1, operation_id="work", reason="skew", actor_id="user")
        with root.db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                record_discrepancy_on(
                    conn,
                    replace(root.binding, root_id="other"),
                    sha256=KEY,
                    incarnation=1,
                    operation_id="work",
                    reason="skew",
                    actor_id="user",
                )
            for sha256, incarnation, operation_id, reason, actor_id in (
                (KEY.upper(), 1, "work", "skew", "user"),
                (KEY, True, "work", "skew", "user"),
                (KEY, 0, "work", "skew", "user"),
                (KEY, 2**63, "work", "skew", "user"),
                (KEY, 1, "", "skew", "user"),
                (KEY, 1, "work", "", "user"),
                (KEY, 1, "work", "bad\x00reason", "user"),
                (KEY, 1, "work", "\udcff", "user"),
                (KEY, 1, "work", "skew", "user" * 33),
            ):
                with pytest.raises(PayloadLedgerError):
                    record_discrepancy_on(
                        conn,
                        root.binding,
                        sha256=sha256,
                        incarnation=incarnation,
                        operation_id=operation_id,
                        reason=reason,
                        actor_id=actor_id,
                    )
            assert conn.execute(select(events)).all() == []
            assert conn.execute(select(quarantine)).all() == []

    @pytest.mark.usefixtures("ignore_original")
    def test_handled_failure_rolls_back_only_the_event_pair(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError, record_discrepancy_on

        with root.db.write_connection() as conn:
            first = record_discrepancy_on(
                conn, root.binding, sha256="a" * 64, incarnation=2, operation_id="first", reason="missing", actor_id="worker"
            )
            with pytest.raises(PayloadDiscrepancyError):
                record_discrepancy_on(
                    conn, root.binding, sha256="b" * 64, incarnation=2, operation_id="middle", reason="missing", actor_id="worker"
                )
            last = record_discrepancy_on(
                conn, root.binding, sha256="a" * 64, incarnation=2, operation_id="last", reason="skew", actor_id="worker"
            )
        assert first != last
        with root.db.connection() as conn:
            assert set(conn.scalars(select(events.c.event_id).where(events.c.event_kind == PayloadAuditEventKind.DISCREPANCY))) == {
                first,
                last,
            }
            assert set(conn.scalars(select(quarantine.c.original_event_id))) == {first, last}

    def test_a_file_that_is_not_shown_keeps_its_evidence_and_opens_no_quarantine(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import matches_observation_on

        first, pending, observed = _miss(root, SHARED)
        _observe(root, pending, observed)
        with root.db.write_connection() as conn:
            event = conn.execute(select(events).where(events.c.event_id == observed.event_id)).one()
            assert (event.operation_id, event.actor_id, event.event_kind) == (pending.attempt_id, "worker", "DISCREPANCY")
            assert json.loads(event.evidence_json) == {
                "kind": "visibility",
                "incarnation": 1,
                "byte_receipt": first.members[0].byte_receipt,
                "temp_id": pending.members[0].temp_id,
                "quarantine_ids": [],
            }
            assert conn.execute(select(quarantine)).all() == []
            assert inspect_protection_on(conn, root.binding, sha256=KEY, incarnation=1) is ProtectionState.PROTECTED
            assert matches_observation_on(conn, root.binding, _altered(observed))
            for other in (
                _altered(observed, sha256="a" * 64),
                _altered(observed, byte_receipt="different"),
                _altered(observed, kind=files.MissKind.MISSING),
                _altered(observed, binding=replace(root.binding, root_id="f" * 32)),
                _altered(observed, binding=replace(root.binding, store_id="f" * 32)),
            ):
                assert not matches_observation_on(conn, other.binding, other)
        assert root.claim(supplied=False).members[0].quarantine_ids == ()

    def test_repair_records_the_reinstall_and_leaves_quarantine_open(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import matches_observation_on, matches_repair_on

        first, pending, observed = _miss(root)
        _observe(root, pending, observed)
        with root.db.connection() as conn:
            original = conn.execute(select(events).where(events.c.event_id == observed.event_id)).one()
            assert (original.operation_id, original.actor_id, original.event_kind) == (pending.attempt_id, "worker", "DISCREPANCY")
            assert json.loads(original.evidence_json) == {
                "kind": "missing",
                "incarnation": 1,
                "byte_receipt": first.members[0].byte_receipt,
                "temp_id": pending.members[0].temp_id,
                "quarantine_ids": [],
            }
            assert not root.path.exists()
            assert conn.execute(select(quarantine.c.repair_event_id, quarantine.c.clearance_event_id)).one() == (None, None)
        sealed, proof, repair_id = _repair(root, observed)
        assert files.read_held(root.binding, proof.verified, policy=LOCAL) == DATA
        with root.db.connection() as conn:
            assert matches_observation_on(conn, root.binding, observed)
            assert matches_repair_on(conn, root.binding, observed, sealed, proof=proof)
            assert not matches_repair_on(conn, root.binding, observed, sealed, proof=replace(proof, temp_id="f" * 32))
            repair = conn.execute(select(events).where(events.c.event_id == repair_id)).one()
            assert (repair.operation_id, repair.actor_id, repair.event_kind) == (sealed.attempt_id, "worker", "REPAIR")
            evidence = json.loads(repair.evidence_json)
            assert evidence["original_event_id"] == observed.event_id
            assert evidence["original_attempt_id"] == pending.attempt_id
            assert evidence["temp_id"] == proof.temp_id
            assert evidence["byte_receipt"] == first.members[0].byte_receipt
            row = conn.execute(select(quarantine)).one()
            assert (row.original_event_id, row.repair_event_id, row.clearance_event_id) == (observed.event_id, repair_id, None)
        assert root.claim(supplied=False).members[0].quarantine_ids == (observed.event_id,)

    def test_clearance_requires_exact_repair_and_operator_and_preserves_protection(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import (
            clear_quarantine_on,
            matches_clearance_on,
            matches_observation_on,
            matches_repair_on,
        )

        _, pending, observed = _miss(root)
        _observe(root, pending, observed)
        sealed, proof, repair_id = _repair(root, observed)
        with root.db.write_connection() as conn:
            assert inspect_protection_on(conn, root.binding, sha256=KEY, incarnation=1) is ProtectionState.QUARANTINED
            for wrong_id, operator in (("wrong", "operator"), (repair_id, "")):
                with pytest.raises(PayloadLedgerError):
                    clear_quarantine_on(
                        conn, root.binding, observed, sealed, proof=proof, repair_event_id=wrong_id, operation_id="clear", actor_id=operator
                    )
            assert not conn.scalar(select(events.c.event_id).where(events.c.event_kind == PayloadAuditEventKind.CLEARANCE))
        with durable_transaction(
            root.db,
            confirm=lambda conn: matches_clearance_on(
                conn,
                root.binding,
                observed,
                sealed,
                proof=proof,
                repair_event_id=repair_id,
                clearance_event_id=clearance_id,
                operation_id="clear",
                actor_id="operator",
            ),
        ) as conn:
            clearance_id = clear_quarantine_on(
                conn, root.binding, observed, sealed, proof=proof, repair_event_id=repair_id, operation_id="clear", actor_id="operator"
            )
        with root.db.write_connection() as conn:
            assert inspect_protection_on(conn, root.binding, sha256=KEY, incarnation=1) is ProtectionState.PROTECTED
            assert matches_observation_on(conn, root.binding, observed)
            assert matches_repair_on(conn, root.binding, observed, sealed, proof=proof)
            assert not matches_clearance_on(
                conn,
                root.binding,
                observed,
                sealed,
                proof=proof,
                repair_event_id=repair_id,
                clearance_event_id=clearance_id,
                operation_id="clear",
                actor_id="different",
            )
            with pytest.raises(PayloadLedgerError):
                clear_quarantine_on(
                    conn,
                    root.binding,
                    observed,
                    sealed,
                    proof=proof,
                    repair_event_id=repair_id,
                    operation_id="duplicate",
                    actor_id="operator",
                )
            clearance = conn.execute(select(events).where(events.c.event_kind == PayloadAuditEventKind.CLEARANCE)).one()
            assert (clearance.event_id, clearance.actor_id, clearance.operation_id) == (clearance_id, "operator", "clear")
            evidence = json.loads(clearance.evidence_json)
            assert (evidence["original_event_id"], evidence["repair_event_id"]) == (observed.event_id, repair_id)
            row = conn.execute(select(quarantine)).one()
            assert (row.original_event_id, row.repair_event_id, row.clearance_event_id) == (observed.event_id, repair_id, clearance_id)
        assert root.claim(supplied=False).members[0].quarantine_ids == ()

    def test_repeated_held_miss_after_repair_requires_fresh_evidence(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import clear_quarantine_on, matches_observation_on, observe_on

        first, pending, observed = _miss(root)
        _observe(root, pending, observed)
        sealed, proof, repair_id = _repair(root, observed)
        root.path.rename(root.path.with_name("unavailable-again"))
        with pytest.raises(files.MissingPayloadError) as error:
            files.read_held(root.binding, first.members[0], policy=LOCAL)
        newer = error.value.observation
        assert newer.event_id != observed.event_id
        assert newer.quarantine_ids == ()
        with durable_transaction(root.db, confirm=lambda conn: matches_observation_on(conn, root.binding, newer)) as conn:
            observe_on(conn, root.binding, first, newer)
        with root.db.write_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                clear_quarantine_on(
                    conn, root.binding, observed, sealed, proof=proof, repair_event_id=repair_id, operation_id="clear", actor_id="operator"
                )
            assert set(conn.execute(select(quarantine.c.original_event_id, quarantine.c.clearance_event_id))) == {
                (observed.event_id, None),
                (newer.event_id, None),
            }

    @pytest.mark.usefixtures("ignore_repair")
    def test_suppressed_repair_link_rolls_back_event_and_keeps_quarantine(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError, record_repair_on

        _, pending, observed = _miss(root)
        _observe(root, pending, observed)
        fresh = root.claim()
        proof = files.repair_member(
            root.binding, fresh, fresh.members[0], content=DATA, observation=observed, event_id=observed.event_id, policy=LOCAL
        )
        with root.db.write_connection() as conn:
            sealed = seal_on(conn, root.binding, fresh, verified=(proof.verified,))
            with pytest.raises(PayloadDiscrepancyError, match="transition"):
                record_repair_on(conn, root.binding, observed, sealed, proof=proof)
        with root.db.connection() as conn:
            assert conn.execute(select(quarantine.c.repair_event_id, quarantine.c.clearance_event_id)).one() == (None, None)
            assert conn.execute(select(events).where(events.c.event_kind == PayloadAuditEventKind.REPAIR)).all() == []

    def test_stale_or_unrelated_observations_refuse_without_writes(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import observe_on

        _, pending, observed = _miss(root)
        with root.db.write_connection() as conn:
            for changed in (
                replace(observed, binding=replace(root.binding, namespace="other")),
                replace(observed, sha256="a" * 64),
                replace(observed, attempt_id="e" * 32),
                replace(observed, incarnation=True),
                replace(observed, incarnation=2),
                replace(observed, byte_receipt="different"),
                replace(observed, temp_id=None),
                replace(observed, quarantine_ids=("missing",)),
                replace(observed, kind=cast(files.MissKind, "missing")),
            ):
                with pytest.raises(PayloadLedgerError):
                    observe_on(conn, root.binding, pending, changed)
            abort_on(conn, root.binding, pending, disposition_id="failed")
            with pytest.raises(PayloadLedgerError):
                observe_on(conn, root.binding, pending, observed)
            assert conn.execute(select(quarantine)).all() == []
            assert conn.execute(select(events).where(events.c.event_kind == PayloadAuditEventKind.DISCREPANCY)).all() == []

    def test_repair_requires_this_installation_and_can_only_link_once(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import record_repair_on

        _, pending, observed = _miss(root)
        _observe(root, pending, observed)
        fresh = root.claim()
        proof = files.repair_member(
            root.binding, fresh, fresh.members[0], content=DATA, observation=observed, event_id=observed.event_id, policy=LOCAL
        )
        with root.db.write_connection() as conn:
            sealed = seal_on(conn, root.binding, fresh, verified=(proof.verified,))
            for wrong in (
                cast(files.VerifiedRepair, proof.verified),
                replace(proof, temp_id="a" * 32),
                replace(proof, original_event_id="a" * 32),
                replace(proof, verified=replace(proof.verified, quarantine_ids=())),
            ):
                with pytest.raises(PayloadLedgerError):
                    record_repair_on(conn, root.binding, observed, sealed, proof=wrong)
            assert conn.execute(select(events).where(events.c.event_kind == PayloadAuditEventKind.REPAIR)).all() == []
            repair_id = record_repair_on(conn, root.binding, observed, sealed, proof=proof)
            with pytest.raises(PayloadLedgerError):
                record_repair_on(conn, root.binding, observed, sealed, proof=proof)
            assert conn.scalars(select(events.c.event_id).where(events.c.event_kind == PayloadAuditEventKind.REPAIR)).all() == [repair_id]

    def test_clearance_survives_repair_owner_retirement(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import clear_quarantine_on

        _, pending, observed = _miss(root)
        _observe(root, pending, observed)
        sealed, proof, repair_id = _repair(root, observed)
        with root.db.write_connection() as conn:
            retire_staging_on(conn, root.binding, root.authority, retirement_id="finished")
        with root.db.write_connection() as conn:
            assert inspect_protection_on(conn, root.binding, sha256=KEY, incarnation=1) is ProtectionState.QUARANTINED
            clear_quarantine_on(
                conn, root.binding, observed, sealed, proof=proof, repair_event_id=repair_id, operation_id="clear", actor_id="operator"
            )
            assert inspect_protection_on(conn, root.binding, sha256=KEY, incarnation=1) is ProtectionState.CLEAR


class TestSQLiteDiscrepancy(DiscrepancyCases):
    """Shared cases on file-backed SQLite."""

    def test_after_trigger_cannot_attach_a_repair_to_the_original_insert(self, root: _Root) -> None:
        from elspeth.core.payload_ledger.discrepancy import PayloadDiscrepancyError, record_discrepancy_on

        with root.db.write_connection() as conn:
            # SQLite RETURNING reflects the insert before the AFTER trigger.
            conn.exec_driver_sql(
                "CREATE TRIGGER premature_repair AFTER INSERT ON payload_quarantine BEGIN "
                "INSERT INTO payload_audit_events VALUES ('unexpected', NEW.namespace, NEW.sha256, 'REPAIR', "
                "'other', 'other', CURRENT_TIMESTAMP, '{}'); "
                "UPDATE payload_quarantine SET repair_event_id = 'unexpected' WHERE original_event_id = NEW.original_event_id; END"
            )
            with pytest.raises(PayloadDiscrepancyError):
                record_discrepancy_on(
                    conn, root.binding, sha256=KEY, incarnation=1, operation_id="work", reason="missing", actor_id="planner"
                )
            assert conn.execute(select(events)).all() == []
            assert conn.execute(select(quarantine)).all() == []
