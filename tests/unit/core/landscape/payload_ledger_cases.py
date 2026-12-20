"""Shared SQLite and PostgreSQL cases for the Landscape payload ledger."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import CheckConstraint, Delete, Insert, Table, Update, inspect, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.schema import CreateTable

from elspeth.core.landscape.database import LandscapeDB, LandscapeSchemaShape, SchemaCompatibilityError, probe_schema_shape
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import _utc
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadAuditEventKind,
    PayloadDigestState,
    PayloadProvisioningState,
    metadata,
    schema_identity_table,
)
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import (
    payload_audit_events_table as events,
)
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import (
    payload_digests_table as digests,
)
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_manifest_members_table as manifest
from elspeth.core.landscape.schema import (
    payload_namespaces_table as namespaces,
)
from elspeth.core.landscape.schema import (
    payload_purge_intents_table as intents,
)
from elspeth.core.landscape.schema import (
    payload_quarantine_table as quarantine,
)
from elspeth.core.landscape.schema import (
    payload_store_identity_table as stores,
)
from elspeth.core.schema_shape import collect_metadata_shape_issues
from tests.fixtures.schema_mutations import copy_metadata_for_mutation

_SHA256 = "0123456789abcdef" * 4
_NOW = datetime(2026, 12, 16, tzinfo=UTC)
_STORE = stores.insert().values(singleton_id=1, store_id="store")
_EPOCH = epochs.insert().values(namespace="ns", epoch_id="epoch", executor_id="executor", storage="local", state="OPEN", opened_at=_NOW)
_NAMESPACE = namespaces.insert().values(
    namespace="ns", root_id="root", store_id="store", state=PayloadProvisioningState.PENDING, schema_epoch=SQLITE_SCHEMA_EPOCH
)
_DIGEST = digests.insert().values(
    namespace="ns", sha256=_SHA256, state=PayloadDigestState.ACTIVE, incarnation=1, byte_receipt=None, protection_hint=0
)
_INTENT = intents.insert().values(namespace="ns", owner_id="owner", ticket=2, expires_at=_NOW, cooldown_until=_NOW + timedelta(seconds=1))
_EVENT = events.insert().values(
    event_id="event",
    namespace="ns",
    sha256=_SHA256,
    event_kind="DECISION",
    operation_id="op",
    actor_id="operator",
    recorded_at=_NOW,
    evidence_json='{"observed":true}',
)
_ORIGINAL = quarantine.insert().values(namespace="ns", sha256=_SHA256, original_event_id="DISCREPANCY")
_KINDS = ("DECISION", "DISCREPANCY", "REPAIR", "CLEARANCE")


def _register(db: LandscapeDB) -> None:
    with db.write_connection() as conn:
        conn.execute(_STORE)
        conn.execute(_NAMESPACE)
        conn.execute(namespaces.update().values(state=PayloadProvisioningState.READY))


def _reject(db: LandscapeDB, statement: Insert | Update | Delete, reason: str, *, width: bool = False) -> None:
    """Require the intended refusal and unchanged rows after rollback."""
    table = statement.table
    assert isinstance(table, Table)
    rows = select(table).order_by(*table.primary_key.columns)
    with db.connection() as conn:
        before = conn.execute(rows).all()
    if width and db.engine.dialect.name == "postgresql":
        # VARCHAR assignment precedes CHECK evaluation.
        from psycopg.errors import StringDataRightTruncation

        with pytest.raises(DataError) as failure, db.write_connection() as conn:
            conn.execute(statement)
        assert type(failure.value) is DataError
        assert type(failure.value.orig) is StringDataRightTruncation
    else:
        with pytest.raises(IntegrityError) as error, db.write_connection() as conn:
            conn.execute(statement)
        assert type(error.value) is IntegrityError
        if db.engine.dialect.name == "sqlite":
            expected = f"CHECK constraint failed: {reason}" if reason.startswith("ck_") else reason
            assert str(error.value.orig) == expected
        elif reason.endswith("transition refused"):
            assert str(error.value.orig).splitlines()[0] == reason
        else:
            from psycopg import IntegrityError as PostgresIntegrityError

            assert isinstance(error.value.orig, PostgresIntegrityError)
            assert error.value.orig.diag.constraint_name == reason
    with db.connection() as conn:
        assert conn.execute(rows).all() == before


def _duplicate(db: LandscapeDB, statement: Insert, constraint: str) -> None:
    reason = f"{statement.table.name} already registered" if db.engine.dialect.name == "sqlite" else constraint
    _reject(db, statement, reason)


def _insert_at_limit(db: LandscapeDB, statement: Insert, **fields: str) -> None:
    valid = statement.values(fields)
    for field, value in fields.items():
        _reject(db, valid.values({field: value + "x"}), f"ck_payload_{field}_storage", width=True)
    with db.write_connection() as conn:
        conn.execute(valid)
    with db.connection() as conn:
        row = conn.execute(select(statement.table)).mappings().one()
        for field, value in fields.items():
            assert row[field] == value


def _assert_index(db: LandscapeDB, predicate: str) -> None:
    indexes = inspect(db.engine).get_indexes(quarantine.name)
    (index,) = [item for item in indexes if item["name"] == "ix_payload_quarantine_unresolved"]
    assert index["column_names"] == ["namespace", "sha256"]
    assert not index["unique"]
    where = str(index["dialect_options"][f"{db.engine.dialect.name}_where"])
    assert where in (predicate, f"({predicate})")


def _assert_refused(db: LandscapeDB, expected: LandscapeSchemaShape = LandscapeSchemaShape.DIVERGENT) -> None:
    assert probe_schema_shape(db.engine) is expected
    with pytest.raises(SchemaCompatibilityError) as error:
        LandscapeDB.from_url(db.connection_string)
    assert type(error.value) is SchemaCompatibilityError
    assert not error.value.additive_index_upgrade
    assert probe_schema_shape(db.engine) is expected


_DEADLINE = _NOW + timedelta(hours=1)
_HOLDER = holders.insert().values(
    kind="RUN",
    holder_id="run",
    generation=1,
    namespace="ns",
    state="STAGING",
    owner_id="owner",
    request_id="request",
    reservation_id="d" * 32,
    expire_unadmitted=True,
    created_at=_NOW,
    reserved_until=_DEADLINE,
    expires_at=_DEADLINE,
)
_ATTEMPT = attempts.insert().values(
    kind="RUN",
    holder_id="run",
    generation=1,
    namespace="ns",
    attempt_id="a" * 32,
    state="PENDING",
    worker_id="worker",
    member_count=1,
    manifest_hash=_SHA256,
    admitted_at=_NOW,
)
_MEMBER = manifest.insert().values(attempt_id="a" * 32, sha256=_SHA256, supplied=True)
_ACQUIRED = acquisitions.insert().values(
    attempt_id="a" * 32,
    namespace="ns",
    sha256=_SHA256,
    incarnation=1,
    temp_id="b" * 32,
    supplied=True,
)
_CLAIM = claims.insert().values(
    namespace="ns",
    sha256=_SHA256,
    kind="RUN",
    holder_id="run",
    generation=1,
    attempt_id="a" * 32,
    incarnation=1,
    state="PENDING",
)


class PayloadLedgerSchemaCases:
    """Each case receives a fresh, independently reopenable Landscape."""

    def test_only_run_holders_can_opt_into_unadmitted_expiry(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        _reject(ledger_db, _HOLDER.values(kind="SHARE", expire_unadmitted=True), "ck_payload_holder_expiry_scope")
        with ledger_db.write_connection() as conn:
            conn.execute(_HOLDER.values(expire_unadmitted=True))
        _reject(
            ledger_db,
            holders.update().values(state="ACTIVE", expires_at=None, expire_unadmitted=False),
            "payload_holders transition refused",
        )
        with ledger_db.write_connection() as conn:
            assert conn.execute(holders.update().values(state="ACTIVE", expires_at=None)).rowcount == 1
            assert conn.scalar(select(holders.c.expire_unadmitted)) is True

    def test_only_exact_committed_dispositions_can_end_attempt_protection(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        with db.write_connection() as conn:
            for statement in (_DIGEST, _HOLDER, _ATTEMPT, _MEMBER):
                conn.execute(statement)
        for table, statement in ((acquisitions, _ACQUIRED), (claims, _CLAIM)):
            _reject(db, statement.values(protection_ended_by="future"), f"{table.name} transition refused")
            with db.write_connection() as conn:
                conn.execute(statement)
            _reject(db, table.update().values(protection_ended_by="future"), f"{table.name} transition refused")
        with db.write_connection() as conn:
            conn.execute(attempts.update().values(state="INVALIDATED", disposition_id="cancelled", invalidated_at=_NOW))
        _reject(db, acquisitions.update().values(protection_ended_by="cancelled"), "payload_acquisitions transition refused")
        for table in (claims, acquisitions):
            _reject(db, table.update().values(protection_ended_by="unrelated"), f"{table.name} transition refused")
            with db.write_connection() as conn:
                assert conn.execute(table.update().values(protection_ended_by="cancelled")).rowcount == 1
            _reject(db, table.update().values(protection_ended_by=None), f"{table.name} transition refused")
        with db.write_connection() as conn:
            conn.execute(attempts.update().values(state="REAPED"))
            for table in (claims, acquisitions):
                assert conn.execute(select(table.c.protection_ended_by)).scalar_one() == "cancelled"

    def test_published_fields_and_edges_require_exact_obligations(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.landscape.schema import (
            payload_associations_table,
            payload_declarations_table,
            payload_edges_table,
            payload_obligations_table,
            payload_publications_table,
        )

        db = ledger_db
        _register(db)
        identity = {"namespace": "ns", "kind": "RUN", "holder_id": "run", "generation": 1}
        with db.write_connection() as conn:
            for statement in (_HOLDER, _DIGEST, _ATTEMPT, _MEMBER, _ACQUIRED, _CLAIM):
                conn.execute(statement)
            conn.execute(acquisitions.update().values(byte_receipt="verified"))
            conn.execute(claims.update().values(state="SEALED"))
            conn.execute(attempts.update().values(state="SEALED", sealed_at=_NOW))
            conn.execute(
                payload_publications_table.insert().values(
                    **identity,
                    publication_id="pub",
                    operation_id="operation",
                    owner_table="operations",
                    owner_key="operation",
                    manifest_hash=_SHA256,
                    member_count=1,
                    published_at=_NOW,
                )
            )
        field = payload_associations_table.insert().values(
            publication_id="pub", namespace="ns", field_name="output_data_ref", sha256=_SHA256, incarnation=1, critical=True
        )
        obligation = payload_obligations_table.insert().values(
            **identity, publication_id="pub", sha256=_SHA256, incarnation=1, attempt_id="a" * 32, critical=True
        )
        fk = "FOREIGN KEY constraint failed"
        sqlite = db.engine.dialect.name == "sqlite"
        _reject(db, field, fk if sqlite else "fk_payload_association_obligation")
        _reject(db, obligation.values(incarnation=2), fk if sqlite else "fk_payload_obligation_claim")
        with db.write_connection() as conn:
            conn.execute(obligation)
            conn.execute(field)
            conn.execute(
                payload_declarations_table.insert().values(
                    publication_id="pub", operation_id="operation", kind="SOURCE_LOAD", metadata_sha256=_SHA256, edge_count=0
                )
            )
        _reject(db, field.values(field_name="different", incarnation=2), fk if sqlite else "fk_payload_association_obligation")
        edge = payload_edges_table.insert().values(
            publication_id="pub",
            role="SNAPSHOT_CHILD",
            namespace="ns",
            left_sha256=_SHA256,
            left_incarnation=1,
            right_sha256="e" * 64,
            right_incarnation=1,
        )
        _reject(db, edge, fk if sqlite else "fk_payload_edge_right")
        _reject(db, payload_associations_table.update().values(critical=False), "payload_associations transition refused")
        _reject(db, payload_declarations_table.update().values(edge_count=1), "payload_declarations transition refused")

    def test_only_one_live_reservation_and_permit_owns_a_member(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.landscape.schema import (
            payload_members_table,
            payload_permits_table,
            payload_reservations_table,
            payload_work_table,
        )

        db = ledger_db
        _register(db)
        work = payload_work_table.insert().values(
            work_id="work",
            namespace="ns",
            kind="PURGE",
            seed_sha256=_SHA256,
            seed_incarnation=1,
            revision=1,
            topology_revision=0,
            state="APPROVED",
            planner_id="planner",
            created_at=_NOW,
            cutoff=_NOW,
            member_count=1,
        )
        version = {"namespace": "ns", "sha256": _SHA256, "work_id": "work", "incarnation": 1}
        member = payload_members_table.insert().values(**version, state="VERIFIED", discovery_ordinal=0)
        reservation = payload_reservations_table.insert().values(
            **version,
            epoch_id="epoch",
            origin="ABSENT",
            original_hint=0,
            reserved_at=_NOW,
            state="HELD",
        )
        permit = payload_permits_table.insert().values(
            **version,
            issuance_id="first",
            executor_id="executor",
            epoch_id="epoch",
            state="ISSUING",
            issued_at=_NOW,
        )
        with db.write_connection() as conn:
            conn.execute(_EPOCH)
            conn.execute(work)
            conn.execute(member)
            conn.execute(work.values(work_id="rival", seed_sha256="a" * 64))
        sqlite = db.engine.dialect.name == "sqlite"
        _reject(db, member.values(work_id="rival"), "payload_members already registered" if sqlite else "uq_payload_member_frozen")
        _reject(db, reservation.values(original_receipt="stale"), "ck_payload_reservation_origin")
        with db.write_connection() as conn:
            conn.execute(reservation)
            conn.execute(payload_members_table.update().values(state="RESERVED"))
            conn.execute(payload_work_table.update().where(payload_work_table.c.work_id == "work").values(state="ADMITTED"))
            conn.execute(permit)
        _reject(db, payload_reservations_table.update().values(origin="ACTIVE"), "payload_reservations transition refused")
        if sqlite:
            _reject(db, permit.values(issuance_id="again").prefix_with("OR REPLACE"), "payload_permits already registered")
        else:
            # All three unique indexes apply to this request. PostgreSQL can
            # report any of them first depending on physical index order.
            from psycopg.errors import UniqueViolation

            with pytest.raises(IntegrityError) as failure, db.write_connection() as conn:
                conn.execute(permit.values(issuance_id="again"))
            assert isinstance(failure.value.orig, UniqueViolation)
            assert failure.value.orig.diag.constraint_name in {
                "uq_payload_permit_member",
                "uq_payload_permit_executor",
                "uq_payload_permit_digest",
            }
        done = payload_permits_table.update().values(state="RESOLVED", disposition_id="proof", disposed_at=_NOW)
        _reject(db, done, "ck_payload_permit_proof")
        with db.write_connection() as conn:
            conn.execute(done.values(proof_json='{"verified":true}'))
            conn.execute(permit.values(issuance_id="again"))
        _reject(db, payload_permits_table.delete(), "payload_permits transition refused")
        _reject(db, done.values(proof_json="changed"), "payload_permits transition refused")

    def test_import_receipt_uses_one_grant_and_one_destination(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.landscape.schema import payload_grants_table, payload_imports_table, payload_pins_table

        db = ledger_db
        _register(db)
        grant = payload_grants_table.insert().values(
            namespace="ns",
            kind="SHARE",
            holder_id="run",
            generation=1,
            opened_at=_NOW,
            expires_at=_DEADLINE,
            scope="review",
            grant_hash=_SHA256,
        )
        pin = payload_pins_table.insert().values(
            pin_id="pin",
            namespace="ns",
            kind="SHARE",
            holder_id="run",
            generation=1,
            owner_id="reader",
            issued_at=_NOW,
            expires_at=_DEADLINE,
            member_count=1,
            manifest_hash=_SHA256,
        )
        acceptance = payload_imports_table.insert().values(
            import_id="import",
            pin_id="pin",
            destination_id="destination",
            manifest_hash=_SHA256,
            accepted_at=_NOW,
        )
        with db.write_connection() as conn:
            conn.execute(_HOLDER.values(kind="SHARE", state="ACTIVE", expire_unadmitted=False))
        _reject(db, grant.values(expires_at=_NOW), "ck_payload_grant_window")
        _reject(db, pin.values(member_count=0), "ck_payload_pin_size")
        _reject(db, pin.values(expires_at=_NOW), "ck_payload_pin_window")
        with db.write_connection() as conn:
            conn.execute(grant)
            conn.execute(pin)
            conn.execute(acceptance)
            conn.execute(payload_grants_table.update().values(closed_at=_DEADLINE))
            conn.execute(payload_pins_table.update().values(released_at=_DEADLINE))
        _reject(db, payload_grants_table.update().values(closed_at=None), "payload_grants transition refused")
        _reject(db, payload_pins_table.update().values(released_at=None), "payload_pins transition refused")
        _reject(db, payload_imports_table.update().values(destination_id="elsewhere"), "payload_imports transition refused")
        if db.engine.dialect.name == "sqlite":
            _reject(db, acceptance.values(import_id="later").prefix_with("OR REPLACE"), "payload_imports already registered")
        else:
            _reject(db, acceptance.values(import_id="later"), "uq_payload_import_destination")

    def test_payload_epoch_keeps_the_executor_and_close_record(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            conn.execute(_EPOCH)
        _reject(ledger_db, epochs.update().values(state="CLOSED"), "payload_epochs transition refused")
        close = epochs.update().values(state="CLOSED", closed_at=_DEADLINE, close_id="receipt")
        _reject(ledger_db, close.values(executor_id="other"), "payload_epochs transition refused")
        if ledger_db.engine.dialect.name == "sqlite":
            _reject(ledger_db, _EPOCH.values(epoch_id="second").prefix_with("OR REPLACE"), "payload_epochs already registered")
        else:
            _reject(ledger_db, _EPOCH.values(epoch_id="second"), "uq_payload_epoch_open")
        with ledger_db.write_connection() as conn:
            conn.execute(close)
            conn.execute(_EPOCH.values(epoch_id="second"))
        _reject(ledger_db, epochs.update().values(close_id="changed"), "payload_epochs transition refused")
        _reject(ledger_db, epochs.delete(), "payload_epochs transition refused")

    def test_committed_sidecar_offsets_are_retained_per_destination(self, ledger_db: LandscapeDB) -> None:
        from elspeth.core.landscape.schema import sidecar_journal_receipts_table as receipts

        receipt = receipts.insert().values(
            journal_owner="a" * 64, sequence=1, batch_id="b" * 32, start_offset=0, end_offset=48, payload_sha256="e" * 64
        )
        _reject(ledger_db, receipt.values(end_offset=0), "ck_sidecar_receipt_offsets")
        _reject(ledger_db, receipt.values(start_offset=-1), "ck_sidecar_receipt_offsets")
        _reject(ledger_db, receipt.values(sequence=0), "ck_sidecar_receipt_sequence")
        with ledger_db.write_connection() as conn:
            conn.execute(receipt)
            conn.execute(receipt.values(journal_owner="c" * 64))
        _reject(ledger_db, receipts.update().values(end_offset=80), "sidecar_journal_receipts transition refused")
        _reject(ledger_db, receipts.delete(), "sidecar_journal_receipts transition refused")
        if ledger_db.engine.dialect.name == "sqlite":
            _reject(ledger_db, receipt.values(sequence=2).prefix_with("OR REPLACE"), "sidecar_journal_receipts already registered")
        else:
            _reject(ledger_db, receipt.values(sequence=2), "uq_sidecar_receipt_batch")

    @pytest.mark.parametrize(
        ("table", "name", "columns", "predicate"),
        [
            ("payload_holders", "ix_payload_holder_staging", "namespace kind expires_at holder_id generation", "STAGING"),
            ("payload_holders", "ix_payload_holder_direct_expiry", "namespace expires_at holder_id generation", "expire_unadmitted"),
            ("payload_attempts", "ix_payload_attempts_invalidated", "namespace attempt_id", "INVALIDATED"),
            ("payload_acquisitions", "ix_payload_acquisition_open", "namespace sha256 incarnation", "protection_ended_by IS NULL"),
            ("payload_claims", "ix_payload_claim_open", "namespace sha256 incarnation", "protection_ended_by IS NULL"),
            ("payload_associations", "ix_payload_association_current", "namespace sha256 incarnation", "retirement_id IS NULL"),
            ("payload_pin_members", "ix_payload_pin_member_open", "namespace sha256 incarnation", "released_at IS NULL"),
        ],
    )
    def test_live_probes_use_narrow_partial_keys(self, ledger_db: LandscapeDB, table: str, name: str, columns: str, predicate: str) -> None:
        engine = ledger_db.engine
        (index,) = [entry for entry in inspect(engine).get_indexes(table) if entry["name"] == name]
        assert index["column_names"] == columns.split()
        assert not index["unique"]
        assert predicate in str(index["dialect_options"][f"{engine.dialect.name}_where"])

    @pytest.mark.parametrize(
        ("table", "ref", "sparse"),
        [
            ("rows", "source_data_ref", True),
            ("tokens", "token_data_ref", True),
            ("operations", "input_data_ref", True),
            ("operations", "output_data_ref", True),
            ("calls", "request_ref", True),
            ("calls", "response_ref", True),
            ("routing_events", "reason_ref", True),
            ("coalesce_effects", "expected_token_data_ref", False),
            ("sink_effect_members", "payload_hash", False),
        ],
    )
    def test_payload_evidence_lookup_uses_digest_first(self, ledger_db: LandscapeDB, table: str, ref: str, sparse: bool) -> None:
        engine = ledger_db.engine
        (index,) = [entry for entry in inspect(engine).get_indexes(table) if entry["name"] == f"ix_{table}_{ref}"]
        # Calls acquire their run identity through the state or operation parent.
        assert index["column_names"] == ([ref] if table == "calls" else [ref, "run_id"])
        assert not index["unique"]
        where = f"{engine.dialect.name}_where"
        if sparse:
            assert f"{ref} IS NOT NULL" in str(index["dialect_options"][where])
        else:
            assert "dialect_options" not in index or where not in index["dialect_options"]

    def test_holder_identity_is_stable_across_promotion_and_retirement(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        _reject(db, _HOLDER.values(generation=0), "ck_payload_holder_generation")
        _reject(db, _HOLDER.values(expires_at=None), "ck_payload_holder_deadline")
        with db.write_connection() as conn:
            conn.execute(_HOLDER)
        promotion = holders.update().values(state="ACTIVE", expires_at=None)
        _reject(db, promotion.values(owner_id="other"), "payload_holders transition refused")
        with db.write_connection() as conn:
            conn.execute(promotion)
        next_generation = _HOLDER.values(generation=2, request_id="retry", reservation_id="e" * 32)
        sqlite = db.engine.dialect.name == "sqlite"
        _reject(db, next_generation, "payload_holders already registered" if sqlite else "uq_payload_holder_live")
        if sqlite:
            _reject(db, next_generation.prefix_with("OR REPLACE"), "payload_holders already registered")
        with db.write_connection() as conn:
            conn.execute(holders.update().values(state="RETIRED", retired_at=_DEADLINE, retirement_id="done"))
        repeated_request = _HOLDER.values(generation=2, reservation_id="e" * 32)
        _reject(db, repeated_request, "payload_holders already registered" if sqlite else "uq_payload_holder_request")
        if sqlite:
            _reject(db, repeated_request.prefix_with("OR REPLACE"), "payload_holders already registered")
            _reject(db, next_generation.values(reservation_id="d" * 32).prefix_with("OR REPLACE"), "payload_holders already registered")
        else:
            _reject(db, next_generation.values(reservation_id="d" * 32), "uq_payload_holder_reservation")
        with db.write_connection() as conn:
            conn.execute(next_generation)
            assert conn.execute(select(holders.c.generation, holders.c.state).order_by(holders.c.generation)).all() == [
                (1, "RETIRED"),
                (2, "STAGING"),
            ]

    def test_reaping_cannot_change_the_invalidation_receipt(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        with db.write_connection() as conn:
            conn.execute(_HOLDER)
        _reject(db, _ATTEMPT.values(member_count=0), "ck_payload_attempt_size")
        _reject(db, _ATTEMPT.values(state="SEALED"), "ck_payload_attempt_outcome")
        _reject(db, _ATTEMPT.values(attempt_id="a" * 31), "ck_payload_attempt_id")
        with db.write_connection() as conn:
            conn.execute(_ATTEMPT)
            conn.execute(attempts.update().values(state="INVALIDATED", disposition_id="stop", invalidated_at=_NOW))
        reap = attempts.update().values(state="REAPED")
        _reject(db, reap.values(disposition_id="changed"), "payload_attempts transition refused")
        _reject(db, reap.values(invalidated_at=_DEADLINE), "payload_attempts transition refused")
        with db.write_connection() as conn:
            conn.execute(reap)
            assert conn.execute(select(attempts.c.state, attempts.c.disposition_id)).one() == ("REAPED", "stop")

    def test_retired_attempt_preserves_its_unverified_children(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        with db.write_connection() as conn:
            for statement in (_HOLDER, _DIGEST, _ATTEMPT, _MEMBER, _ACQUIRED, _CLAIM):
                conn.execute(statement)
            conn.execute(attempts.update().values(state="INVALIDATED", disposition_id="cancel", invalidated_at=_NOW))
        for state in ("INVALIDATED", "REAPED"):
            if state == "REAPED":
                with db.write_connection() as conn:
                    conn.execute(attempts.update().values(state=state))
            _reject(db, acquisitions.update().values(byte_receipt="late"), "payload_acquisitions transition refused")
            _reject(db, claims.update().values(state="SEALED"), "payload_claims transition refused")

    def test_attempt_retains_independent_membership_and_exact_acquisition(self, ledger_db: LandscapeDB) -> None:
        db = ledger_db
        _register(db)
        with db.write_connection() as conn:
            conn.execute(_HOLDER)
            conn.execute(_DIGEST)
            conn.execute(_ATTEMPT)
        sqlite = db.engine.dialect.name == "sqlite"
        fk = "FOREIGN KEY constraint failed"
        _reject(db, _ACQUIRED, fk if sqlite else "fk_payload_acquisition_manifest")
        with db.write_connection() as conn:
            conn.execute(_MEMBER)
        _reject(db, _ACQUIRED.values(temp_id=None), "ck_payload_acquisition_mode")
        _reject(db, _ACQUIRED.values(supplied=False, byte_receipt="earlier"), "ck_payload_acquisition_mode")
        _reject(
            db,
            _ACQUIRED.values(supplied=False, byte_receipt="earlier", temp_id=None),
            fk if sqlite else "fk_payload_acquisition_manifest",
        )
        _reject(db, _CLAIM, fk if sqlite else "fk_payload_claim_acquisition")
        with db.write_connection() as conn:
            conn.execute(_ACQUIRED)
        link = links.insert().values(namespace="ns", attempt_id="a" * 32, sha256=_SHA256)
        _reject(db, link.values(original_event_id="missing"), fk if sqlite else "fk_payload_acquisition_quarantine")
        with db.write_connection() as conn:
            for event_id in ("first", "second"):
                conn.execute(_EVENT.values(event_id=event_id, event_kind="DISCREPANCY"))
                conn.execute(_ORIGINAL.values(original_event_id=event_id))
                conn.execute(link.values(original_event_id=event_id))
            assert set(conn.scalars(select(links.c.original_event_id))) == {"first", "second"}
        _reject(db, _CLAIM.values(incarnation=2), fk if sqlite else "fk_payload_claim_acquisition")
        _reject(db, _CLAIM.values(generation=2), fk if sqlite else "fk_payload_claim_attempt")
        with db.write_connection() as conn:
            conn.execute(_CLAIM)
            conn.execute(acquisitions.update().values(byte_receipt="durable"))
            conn.execute(claims.update().values(state="SEALED"))
            conn.execute(attempts.update().values(state="SEALED", sealed_at=_NOW))
        _reject(db, claims.update().values(state="PENDING"), "payload_claims transition refused")
        _reject(db, acquisitions.update().values(byte_receipt="different"), "payload_acquisitions transition refused")
        _reject(db, manifest.update().values(supplied=False), "payload_manifest_members transition refused")
        _reject(db, attempts.update().values(state="PENDING", sealed_at=None), "payload_attempts transition refused")
        for table in (holders, attempts, manifest, acquisitions, links, claims):
            _reject(db, table.delete(), f"{table.name} transition refused")
        if sqlite:
            for statement in (_ATTEMPT.values(generation=2), _ACQUIRED.values(sha256="d" * 64)):
                _reject(db, statement.prefix_with("OR REPLACE"), f"{statement.table.name} already registered")
        with db.write_connection() as conn:
            assert conn.execute(select(attempts.c.state, attempts.c.worker_id)).one() == ("SEALED", "worker")
            assert conn.execute(select(claims.c.state, claims.c.incarnation)).one() == ("SEALED", 1)
            conn.execute(attempts.update().values(state="RETIRED", disposition_id="done"))

    @pytest.mark.parametrize("offset", [-1, 1], ids=["older", "newer"])
    def test_supported_schema_wall_on_both_dialects(self, ledger_db: LandscapeDB, offset: int) -> None:
        db = ledger_db
        assert probe_schema_shape(db.engine) is LandscapeSchemaShape.MATCHES, collect_metadata_shape_issues(
            inspect(db.engine), metadata, dialect=db.engine.dialect, present_tables=set(metadata.tables)
        )
        with LandscapeDB.from_url(db.connection_string, create_tables=False) as reopened, reopened.connection() as conn:
            assert conn.scalar(select(schema_identity_table.c.schema_epoch)) == SQLITE_SCHEMA_EPOCH
        epoch = SQLITE_SCHEMA_EPOCH + offset
        with db.write_connection() as conn:
            conn.execute(schema_identity_table.update().values(schema_epoch=epoch))
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql(f"PRAGMA user_version = {epoch}")
        _assert_refused(db)
        with db.connection() as conn:
            assert conn.execute(select(schema_identity_table.c.schema_epoch)).scalar_one() == epoch
            if conn.dialect.name == "sqlite":
                assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == epoch

    def test_missing_payload_table(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            intents.drop(conn)
        _assert_refused(ledger_db)
        assert intents.name not in inspect(ledger_db.engine).get_table_names()
        with ledger_db.connection() as conn:
            assert conn.execute(select(schema_identity_table.c.schema_epoch)).scalar_one() == SQLITE_SCHEMA_EPOCH

    def test_additional_table(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("CREATE TABLE extra_ledger_table (id INTEGER PRIMARY KEY)")
        _assert_refused(ledger_db, LandscapeSchemaShape.FOREIGN)
        assert "extra_ledger_table" in inspect(ledger_db.engine).get_table_names()

    def test_missing_unresolved_index(self, ledger_db: LandscapeDB) -> None:
        name = "ix_payload_quarantine_unresolved"
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP INDEX {name}")
        _assert_refused(ledger_db)
        assert name not in {entry["name"] for entry in inspect(ledger_db.engine).get_indexes(quarantine.name)}

    def test_missing_audit_guard(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            suffix = " ON payload_audit_events" if conn.dialect.name == "postgresql" else ""
            conn.exec_driver_sql(f"DROP TRIGGER trg_payload_audit_events_update{suffix}")
        _assert_refused(ledger_db)
        with ledger_db.connection() as conn:
            if conn.dialect.name == "sqlite":
                query = "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_payload_audit_events_update'"
            else:
                query = (
                    "SELECT tgname FROM pg_trigger WHERE tgrelid = 'payload_audit_events'::regclass "
                    "AND tgname = 'trg_payload_audit_events_update'"
                )
            assert conn.exec_driver_sql(query).all() == []

    def test_unresolved_index_predicate(self, ledger_db: LandscapeDB) -> None:
        _assert_index(ledger_db, "clearance_event_id IS NULL")
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("DROP INDEX ix_payload_quarantine_unresolved")
            conn.exec_driver_sql(
                "CREATE INDEX ix_payload_quarantine_unresolved ON payload_quarantine (namespace, sha256) "
                "WHERE clearance_event_id IS NOT NULL"
            )
        _assert_refused(ledger_db)
        _assert_index(ledger_db, "clearance_event_id IS NOT NULL")

    def test_changed_required_check(self, ledger_db: LandscapeDB) -> None:
        name = "ck_payload_intent_ticket"
        with ledger_db.write_connection() as conn:
            if conn.dialect.name == "sqlite":
                # Recreate only the empty leaf table, retaining its listeners.
                changed = copy_metadata_for_mutation(metadata).tables[intents.name]
                changed.constraints.remove(next(c for c in changed.constraints if c.name == name))
                changed.append_constraint(CheckConstraint("ticket >= 0", name=name))
                intents.drop(conn)
                changed.create(conn)
            else:
                conn.exec_driver_sql(f"ALTER TABLE payload_purge_intents DROP CONSTRAINT {name}")
                conn.exec_driver_sql(f"ALTER TABLE payload_purge_intents ADD CONSTRAINT {name} CHECK (ticket >= 0)")
        _assert_refused(ledger_db)
        checks = inspect(ledger_db.engine).get_check_constraints(intents.name)
        (check,) = [item for item in checks if item["name"] == name]
        assert check["sqltext"].strip("() ") == "ticket >= 0"

    def test_ledger_state_vocabularies(self, ledger_db: LandscapeDB) -> None:
        # Exercise the declaration of every legal state without performing a deletion.
        for table, enum, column, check, values in (
            (namespaces, PayloadProvisioningState, "state", "ck_payload_namespace_state", ("PENDING", "READY")),
            (digests, PayloadDigestState, "state", "ck_payload_digest_state", ("ACTIVE", "DELETING", "DELETED")),
            (events, PayloadAuditEventKind, "event_kind", "ck_payload_event_kind", _KINDS),
        ):
            assert tuple(member.value for member in enum) == values
            ddl = str(CreateTable(table).compile(dialect=ledger_db.engine.dialect))
            literals = ", ".join(f"'{value}'" for value in values)
            assert f"CONSTRAINT {check} CHECK ({column} IN ({literals}))" in ddl

    def test_store_and_namespace_insert_checks(self, ledger_db: LandscapeDB) -> None:
        for key in (-1, 0, 2):
            _reject(ledger_db, _STORE.values(singleton_id=key), "ck_payload_store_singleton")
        _reject(ledger_db, _STORE.values(store_id=""), "ck_payload_store_id")
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        for invalid, check in (
            (_NAMESPACE.values(namespace=""), "ck_payload_namespace_identity"),
            (_NAMESPACE.values(root_id=""), "ck_payload_namespace_identity"),
            (_NAMESPACE.values(state="OTHER"), "ck_payload_namespace_state"),
            (_NAMESPACE.values(schema_epoch=SQLITE_SCHEMA_EPOCH - 1), "ck_payload_namespace_epoch"),
            (_NAMESPACE.values(schema_epoch=SQLITE_SCHEMA_EPOCH + 1), "ck_payload_namespace_epoch"),
        ):
            _reject(ledger_db, invalid, check)
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE)
            conn.execute(_NAMESPACE.values(namespace="other", root_id="root2", state="READY"))
        with ledger_db.connection() as conn:
            assert conn.scalars(select(namespaces.c.state).order_by(namespaces.c.namespace)).all() == ["PENDING", "READY"]

    def test_store_retention_before_registration(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
        _reject(ledger_db, stores.update().values(store_id="other"), "payload_store_identity transition refused")
        _reject(ledger_db, stores.delete(), "payload_store_identity transition refused")

    def test_identity_and_root_binding(self, ledger_db: LandscapeDB) -> None:
        unique = inspect(ledger_db.engine).get_unique_constraints(namespaces.name)
        assert [item["column_names"] for item in unique].count(["root_id"]) == 1
        with ledger_db.write_connection() as conn:
            conn.execute(_STORE)
            conn.execute(_NAMESPACE)
        ready = namespaces.update().values(state="READY")
        for statement in (
            namespaces.update().values(state="PENDING"),
            ready.values(namespace="other"),
            ready.values(store_id="other"),
            ready.values(root_id="other"),
            ready.values(schema_epoch=SQLITE_SCHEMA_EPOCH + 1),
        ):
            _reject(ledger_db, statement, "payload_namespaces transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(ready)
        for mutation in (ready, namespaces.update().values(state="PENDING"), namespaces.delete()):
            _reject(ledger_db, mutation, "payload_namespaces transition refused")
        _duplicate(ledger_db, _NAMESPACE.values(namespace="other"), "payload_namespaces_root_id_key")
        _duplicate(ledger_db, _NAMESPACE.values(root_id="other"), "payload_namespaces_pkey")
        with ledger_db.connection() as conn:
            assert conn.execute(select(namespaces)).one() == ("ns", "store", "root", "READY", SQLITE_SCHEMA_EPOCH)

    def test_identifier_widths(self, ledger_db: LandscapeDB) -> None:
        key = "é" * 64
        label = "é" * 128
        original, repair, clearance = ("o" * 64, "r" * 64, "c" * 64)
        _insert_at_limit(ledger_db, _STORE, store_id=key)
        _insert_at_limit(ledger_db, _NAMESPACE, namespace=key, store_id=key, root_id=key)
        _insert_at_limit(ledger_db, _DIGEST, namespace=key, byte_receipt=key)
        _insert_at_limit(ledger_db, _INTENT, namespace=key, owner_id=label)
        _insert_at_limit(
            ledger_db, _EVENT.values(event_kind="DISCREPANCY"), namespace=key, event_id=original, operation_id=label, actor_id=label
        )
        with ledger_db.write_connection() as conn:
            conn.execute(_EVENT.values(namespace=key, event_id=repair, event_kind="REPAIR"))
            conn.execute(_EVENT.values(namespace=key, event_id=clearance, event_kind="CLEARANCE"))
        _insert_at_limit(
            ledger_db, _ORIGINAL, namespace=key, original_event_id=original, repair_event_id=repair, clearance_event_id=clearance
        )

    def test_digest_insert_checks(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        # PostgreSQL coerces numeric input to INTEGER before evaluating this CHECK.
        ddl = str(CreateTable(digests).compile(dialect=ledger_db.engine.dialect))
        assert "CONSTRAINT ck_payload_digest_hint CHECK (protection_hint IN (0, 1))" in ddl
        for invalid, check in (
            (_DIGEST.values(state="DELETED", byte_receipt="receipt"), "ck_payload_deleted_receipt"),
            (_DIGEST.values(incarnation=0), "ck_payload_digest_incarnation"),
            (_DIGEST.values(incarnation=-1), "ck_payload_digest_incarnation"),
            (_DIGEST.values(state="OTHER"), "ck_payload_digest_state"),
            (_DIGEST.values(protection_hint=2), "ck_payload_digest_hint"),
            (_DIGEST.values(protection_hint=-1), "ck_payload_digest_hint"),
            (_DIGEST.values(byte_receipt=""), "ck_payload_digest_receipt"),
        ):
            _reject(ledger_db, invalid, check)
        with ledger_db.write_connection() as conn:
            conn.execute(_DIGEST)
        with ledger_db.connection() as conn:
            assert conn.execute(select(digests)).one() == ("ns", _SHA256, "ACTIVE", 1, None, 0, None)

    def test_digest_shape_on_every_relation(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            conn.execute(_EVENT.values(event_kind="DISCREPANCY", event_id="DISCREPANCY"))
        for statement, check in (
            (_DIGEST, "ck_payload_digest_sha256"),
            (_EVENT, "ck_payload_event_sha256"),
            (_ORIGINAL, "ck_payload_quarantine_sha256"),
        ):
            for invalid in ("a" * 63, "A" * 64, "g" * 64, "G" + "a" * 63, "a" * 32 + "z" + "a" * 31, "a" * 63 + " "):
                _reject(ledger_db, statement.values(sha256=invalid), check)
            _reject(ledger_db, statement.values(sha256="a" * 65), check, width=True)

    def test_digest_key_and_incarnation(self, ledger_db: LandscapeDB) -> None:
        """Check retained keys and the ACTIVE counter across direct writes, without exercising CLOSED origin checks."""
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE.values(namespace="other", root_id="other", state="READY"))
            conn.execute(_DIGEST.values(incarnation=2, byte_receipt="receipt", protection_hint=1))
        _duplicate(ledger_db, _DIGEST, "payload_digests_pkey")
        for statement in (
            digests.update().values(namespace="other"),
            digests.update().values(sha256="b" * 64),
            digests.update().values(incarnation=1, byte_receipt=None),
            digests.update().values(incarnation=3),
            digests.update().values(incarnation=3, byte_receipt=None),
            digests.delete(),
        ):
            _reject(ledger_db, statement, "payload_digests transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(_DIGEST.values(namespace="other", state="DELETED"))
        with ledger_db.connection() as conn:
            assert conn.execute(select(digests).order_by(digests.c.namespace)).tuples().all() == [
                ("ns", _SHA256, "ACTIVE", 2, "receipt", 1, None),
                ("other", _SHA256, "DELETED", 1, None, 0, None),
            ]

    def test_intent_expiry_round_trip(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            expiry = read_landscape_decision_time(conn) + timedelta(seconds=5)
            conn.execute(_INTENT.values(ticket=1, expires_at=expiry, cooldown_until=expiry + timedelta(seconds=1)))
        with ledger_db.connection() as conn:
            stored = conn.execute(select(intents.c.expires_at)).scalar_one()
            if conn.dialect.name == "sqlite":
                # Landscape stores UTC wall time in SQLite's naive DATETIME.
                assert stored == expiry.replace(tzinfo=None)
                restored = _utc(stored)
            else:
                assert stored.utcoffset() is not None
                restored = stored.astimezone(UTC)
        assert restored.tzinfo is UTC
        assert restored == expiry

    def test_intent_ticket_and_window(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        for invalid, check in (
            (_INTENT.values(ticket=0), "ck_payload_intent_ticket"),
            (_INTENT.values(ticket=-1), "ck_payload_intent_ticket"),
            (_INTENT.values(owner_id=""), "ck_payload_intent_owner"),
            (_INTENT.values(cooldown_until=_NOW), "ck_payload_intent_cooldown"),
            (_INTENT.values(cooldown_until=_NOW - timedelta(seconds=1)), "ck_payload_intent_cooldown"),
        ):
            _reject(ledger_db, invalid, check)
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE.values(namespace="other", root_id="other", state="READY"))
            conn.execute(_INTENT)
        _duplicate(ledger_db, _INTENT.values(ticket=3), "payload_purge_intents_pkey")
        for statement in (
            intents.update().values(namespace="other", ticket=3),
            intents.update().values(ticket=1),
            intents.update().values(owner_id="other"),
            intents.update().values(expires_at=_NOW + timedelta(milliseconds=1)),
            intents.update().values(cooldown_until=_NOW + timedelta(seconds=2)),
            intents.delete(),
        ):
            _reject(ledger_db, statement, "payload_purge_intents transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(intents.update().values(expires_at=_NOW - timedelta(seconds=1)))
            conn.execute(intents.update().values(ticket=3, owner_id="other"))
        with ledger_db.connection() as conn:
            assert conn.execute(select(intents.c.ticket, intents.c.owner_id)).one() == (3, "other")

    def test_event_evidence(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        _reject(ledger_db, _EVENT.values(event_kind="OTHER"), "ck_payload_event_kind")
        for field in ("event_id", "operation_id", "actor_id", "evidence_json"):
            _reject(ledger_db, _EVENT.values({field: ""}), "ck_payload_event_evidence")
        with ledger_db.write_connection() as conn:
            for kind in _KINDS:
                conn.execute(_EVENT.values(event_id=kind, event_kind=kind))
        _reject(ledger_db, events.update().values(actor_id="other"), "payload_audit_events transition refused")
        _reject(ledger_db, events.delete().where(events.c.event_id == "DECISION"), "payload_audit_events transition refused")
        with ledger_db.connection() as conn:
            assert set(conn.execute(select(events.c.event_kind, events.c.actor_id)).tuples()) == {(kind, "operator") for kind in _KINDS}

    def test_quarantine_discriminators(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            for kind in _KINDS:
                conn.execute(_EVENT.values(event_id=kind, event_kind=kind))
        for role, expected in (("original", "DISCREPANCY"), ("repair", "REPAIR"), ("clearance", "CLEARANCE")):
            for wrong in (*_KINDS, "OTHER"):
                if wrong == expected:
                    continue
                invalid = _ORIGINAL.values({f"{role}_kind": wrong})
                if role == "original" and wrong in _KINDS:
                    # A matching event isolates the discriminator from its composite FK.
                    invalid = invalid.values(original_event_id=wrong)
                _reject(ledger_db, invalid, f"ck_payload_quarantine_{role}_kind")

    def test_quarantine_event_bindings(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        foreign_keys = {fk["name"]: fk for fk in inspect(ledger_db.engine).get_foreign_keys(quarantine.name)}
        with ledger_db.write_connection() as conn:
            conn.execute(_NAMESPACE.values(namespace="other", root_id="other", state="READY"))
            for kind in _KINDS:
                event = _EVENT.values(event_kind=kind)
                conn.execute(event.values(event_id=kind))
                conn.execute(event.values(event_id=f"{kind}-ns", namespace="other"))
                conn.execute(event.values(event_id=f"{kind}-hash", sha256="b" * 64))
        for role, kind in (("original", "DISCREPANCY"), ("repair", "REPAIR"), ("clearance", "CLEARANCE")):
            name = f"fk_payload_quarantine_{role}"
            fk = foreign_keys[name]
            assert fk["constrained_columns"] == ["namespace", "sha256", f"{role}_kind", f"{role}_event_id"]
            assert fk["referred_table"] == events.name
            assert fk["referred_columns"] == ["namespace", "sha256", "event_kind", "event_id"]
            linked = _ORIGINAL.values(repair_event_id="REPAIR") if role == "clearance" else _ORIGINAL
            # SQLite reports only the FK family. Each insert changes just one valid event link.
            reason = "FOREIGN KEY constraint failed" if ledger_db.engine.dialect.name == "sqlite" else name
            for mismatch in ("DECISION", f"{kind}-ns", f"{kind}-hash"):
                _reject(ledger_db, linked.values({f"{role}_event_id": mismatch}), reason)

    def test_quarantine_evidence(self, ledger_db: LandscapeDB) -> None:
        _register(ledger_db)
        with ledger_db.write_connection() as conn:
            for kind in ("DISCREPANCY", "REPAIR", "CLEARANCE"):
                conn.execute(_EVENT.values(event_id=kind, event_kind=kind))
                conn.execute(_EVENT.values(event_id=f"second-{kind}", event_kind=kind))
        second = _ORIGINAL.values(original_event_id="second-DISCREPANCY")
        for original, clearance in ((_ORIGINAL, "CLEARANCE"), (second, "second-CLEARANCE")):
            _reject(ledger_db, original.values(clearance_event_id=clearance), "ck_payload_quarantine_repair")
        with ledger_db.write_connection() as conn:
            conn.execute(_ORIGINAL)
        update = quarantine.update().where(quarantine.c.original_event_id == "DISCREPANCY")
        _reject(ledger_db, update.values(clearance_event_id="CLEARANCE"), "ck_payload_quarantine_repair")
        for statement in (
            quarantine.delete(),
            update.values(original_event_id="second-DISCREPANCY"),
            update.values(namespace="other"),
            update.values(sha256="b" * 64),
        ):
            _reject(ledger_db, statement, "payload_quarantine transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(second)
            conn.execute(update.values(repair_event_id="REPAIR"))
        for replacement in ("second-REPAIR", None):
            _reject(ledger_db, update.values(repair_event_id=replacement), "payload_quarantine transition refused")
        with ledger_db.write_connection() as conn:
            conn.execute(update.values(clearance_event_id="CLEARANCE"))
        for clearance_id in ("second-CLEARANCE", None):
            _reject(ledger_db, update.values(clearance_event_id=clearance_id), "payload_quarantine transition refused")
        links = select(quarantine.c.original_event_id, quarantine.c.repair_event_id, quarantine.c.clearance_event_id)
        with ledger_db.connection() as conn:
            assert conn.execute(links.where(quarantine.c.clearance_event_id.is_(None))).one() == ("second-DISCREPANCY", None, None)
            assert conn.execute(links.where(quarantine.c.clearance_event_id.is_not(None))).one() == ("DISCREPANCY", "REPAIR", "CLEARANCE")
        with ledger_db.write_connection() as conn:
            conn.execute(
                quarantine.update()
                .where(quarantine.c.original_event_id == "second-DISCREPANCY")
                .values(repair_event_id="second-REPAIR", clearance_event_id="second-CLEARANCE")
            )
        with ledger_db.connection() as conn:
            assert conn.execute(links.where(quarantine.c.clearance_event_id.is_(None))).all() == []
            assert conn.execute(links.where(quarantine.c.original_event_id == "second-DISCREPANCY")).one() == (
                "second-DISCREPANCY",
                "second-REPAIR",
                "second-CLEARANCE",
            )
