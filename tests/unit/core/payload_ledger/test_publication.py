"""Checked publication against real staged and active run authorities."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from sqlite3 import SQLITE_LIMIT_VARIABLE_NUMBER
from sqlite3 import Connection as SQLiteConnection
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import ClaimRequest, SealedAttempt, VerifiedMember
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAuthority,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadLedgerError,
    PayloadPublicationError,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_leader_transaction
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_adjacency_table as adjacency
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_declarations_table as declarations
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_topology_table as topology
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.admission import admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.attempts import claim_on, seal_on
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.payload_ledger.publication import (
    PayloadNeighbor,
    PayloadPublicationDiscrepancy,
    PublicationReceipt,
    SourceLoadDeclaration,
    matches_publication_on,
    neighbors_on,
    prepare_receipt,
    prepare_staging,
    provenance_on,
    publish_on,
    publish_receipt_page_on,
    publish_staging_on,
)
from tests.fixtures.landscape import record_statement_binds
from tests.helpers.payload_pins import header_rows_on
from tests.unit.core.payload_ledger.test_admission import _RUN, _header, _reserve, _seal, _seat

CHILD = "1" * 64
METADATA = "5" * 64
INPUT = "8" * 64


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture
def skip_writes(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_adj BEFORE INSERT ON payload_adjacency WHEN NEW.left_sha256 = '" + CHILD + "' "
            "BEGIN SELECT RAISE(IGNORE); END"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_association BEFORE INSERT ON payload_associations WHEN NEW.field_name = 'omit' "
            "BEGIN SELECT RAISE(IGNORE); END"
        )


def _source_fields(metadata: str = METADATA, child: str = CHILD, source_input: str = INPUT) -> tuple[PayloadAssociation, ...]:
    return (
        PayloadAssociation("output_data_ref", metadata, True),
        PayloadAssociation("source_snapshot_ref", child, True),
        PayloadAssociation("input_data_ref", source_input, False),
    )


@dataclass(frozen=True)
class _Writer:
    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        token = self.authority.token
        assert token is not None
        with fenced_leader_transaction(self.db.engine, token=token, window_seconds=80, verb="publish") as conn:
            yield conn

    def seal(self, *keys: str) -> SealedAttempt:
        with self.transaction() as conn:
            pending = claim_on(
                conn, self.binding, self.authority, attempt_id=uuid4().hex, members=tuple(ClaimRequest(key, True) for key in keys)
            )
        verified = tuple(VerifiedMember.for_attempt(pending, member, byte_receipt=member.sha256) for member in pending.members)
        with self.transaction() as conn:
            return seal_on(conn, self.binding, pending, verified=verified)

    def publish(
        self,
        conn: Connection,
        seals: tuple[SealedAttempt, ...],
        fields: tuple[PayloadAssociation, ...],
        *,
        operation: str = "load",
        publication_id: str = "publish",
        source: SourceLoadDeclaration | None = None,
    ) -> PublicationReceipt:
        return publish_on(
            conn,
            self.binding,
            self.authority,
            publication_id=publication_id,
            operation_id=operation,
            owner_table="operations" if source is not None else "rows",
            owner_key=operation,
            seals=seals,
            associations=fields,
            source_load=source,
        )


def _active_writer(ledger_db: LandscapeDB, tmp_path: Path, run_id: str) -> _Writer:
    admission = _reserve(ledger_db, tmp_path, run_id=run_id)
    coordinator = RunCoordinationRepository(ledger_db.engine)
    with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=run_id, admission=admission, permit=None) as result:
        _header(conn, result, permit=None, run_id=run_id)
        token = _seat(conn, coordinator, run_id=run_id)
    with fenced_leader_transaction(ledger_db.engine, token=token, window_seconds=80, verb="publish") as conn:
        active = resolve_run_authority_on(conn, admission.binding, token=token)
    return _Writer(ledger_db, admission.binding, active)


def _freeze(conn: Connection, writer: _Writer, digest: str) -> None:
    now = read_landscape_decision_time(conn)
    conn.execute(
        work.insert().values(
            work_id="freeze",
            namespace=writer.binding.namespace,
            kind="PURGE",
            seed_sha256=digest,
            seed_incarnation=1,
            revision=1,
            topology_revision=0,
            state="FROZEN",
            planner_id="planner",
            created_at=now,
            cutoff=now,
            member_count=1,
        )
    )
    conn.execute(
        members.insert().values(
            work_id="freeze",
            namespace=writer.binding.namespace,
            sha256=digest,
            incarnation=1,
            state="FROZEN",
            discovery_ordinal=0,
        )
    )


class PublicationCases:
    @pytest.fixture
    def writer(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Writer:
        return _active_writer(ledger_db, tmp_path, _RUN)

    def test_pin_requires_its_exact_published_attempt(self, writer: _Writer) -> None:
        from datetime import timedelta

        from elspeth.contracts.hashing import stable_hash
        from elspeth.core.landscape.schema import payload_pin_members_table, payload_pins_table
        from elspeth.core.payload_ledger.protection import ProtectionState, inspect_protection_on

        first = writer.seal(CHILD)
        second = writer.seal(CHILD)
        holder = writer.authority.holder
        with writer.transaction() as conn:
            now = read_landscape_decision_time(conn)
            writer.publish(conn, (first,), (PayloadAssociation("payload_ref", CHILD, True),))
            conn.execute(
                payload_pins_table.insert().values(
                    pin_id="pin",
                    namespace=writer.binding.namespace,
                    kind=holder.kind,
                    holder_id=holder.holder_id,
                    generation=holder.generation,
                    owner_id="reader",
                    issued_at=now,
                    expires_at=now + timedelta(minutes=1),
                    member_count=1,
                    manifest_hash=stable_hash([(CHILD, "1", second.attempt_id)]),
                )
            )
            conn.execute(
                payload_pin_members_table.insert().values(
                    pin_id="pin", sha256=CHILD, namespace=writer.binding.namespace, incarnation=1, attempt_id=second.attempt_id
                )
            )
            assert inspect_protection_on(conn, writer.binding, sha256=CHILD, incarnation=1) is ProtectionState.INCONSISTENT
            writer.publish(conn, (second,), (PayloadAssociation("payload_ref", CHILD, True),), publication_id="other", operation="other")
            assert inspect_protection_on(conn, writer.binding, sha256=CHILD, incarnation=1) is ProtectionState.PROTECTED

    def test_revival_refuses_live_publication_after_claim_only_retirement(self, writer: _Writer) -> None:
        from elspeth.core.landscape.schema import payload_digests_table as digests
        from tests.unit.core.landscape.payload_ledger_cases import _EPOCH

        first = writer.seal(METADATA)
        holder = writer.authority.holder
        with writer.transaction() as conn:
            writer.publish(conn, (first,), (PayloadAssociation("payload_ref", METADATA, True),))
            conn.execute(
                retirements.insert().values(
                    retirement_id="partial",
                    namespace=writer.binding.namespace,
                    kind=holder.kind,
                    holder_id=holder.holder_id,
                    generation=holder.generation,
                    sha256=METADATA,
                    incarnation=1,
                    critical=True,
                    decision_hash="e" * 64,
                    retired_at=read_landscape_decision_time(conn),
                    state="DUE",
                    revision=1,
                )
            )
            conn.execute(claims.update().values(retirement_id="partial", protection_ended_by="partial"))
            conn.execute(acquisitions.update().values(protection_ended_by="partial"))
            conn.execute(_EPOCH.values(namespace=writer.binding.namespace))
            conn.execute(digests.update().values(state="DELETING", protection_hint=0, purge_epoch="epoch"))
            conn.execute(digests.update().values(state="DELETED", byte_receipt=None, purge_epoch=None))
        with writer.transaction() as conn:
            with pytest.raises(PayloadLedgerError, match="live"):
                claim_on(conn, writer.binding, writer.authority, attempt_id=uuid4().hex, members=(ClaimRequest(METADATA, True),))
            assert conn.execute(select(digests.c.state, digests.c.incarnation)).one() == ("DELETED", 1)

    def test_exact_associations_fold_criticality_without_losing_provenance(self, writer: _Writer) -> None:
        first = writer.seal(METADATA)
        second = writer.seal(CHILD)
        fields = (
            PayloadAssociation("raw_ref", METADATA, True),
            PayloadAssociation("embedded.file", METADATA, False),
            PayloadAssociation("attachment", CHILD, False),
        )
        with writer.transaction() as conn:
            published = writer.publish(conn, (first, second), fields)
        with writer.db.connection() as conn:
            assert matches_publication_on(conn, published)
            assert set(conn.execute(select(associations.c.field_name, associations.c.sha256, associations.c.critical))) == {
                ("raw_ref", METADATA, True),
                ("embedded.file", METADATA, False),
                ("attachment", CHILD, False),
            }
            assert set(conn.execute(select(obligations.c.attempt_id, obligations.c.sha256, obligations.c.critical))) == {
                (first.attempt_id, METADATA, True),
                (second.attempt_id, CHILD, False),
            }
            assert conn.execute(select(declarations.c.kind, declarations.c.edge_count)).one() == ("PLAIN", 0)
            assert conn.execute(select(edges)).first() is None
        with writer.transaction() as conn:
            assert writer.publish(conn, (second, first), fields[::-1]) == published
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, (first, second), fields[1:])
            assert conn.scalars(select(publications.c.publication_id)).all() == [published.publication_id]

    def test_explicit_empty_source_declaration(self, writer: _Writer) -> None:
        with writer.transaction() as conn:
            published = writer.publish(conn, (), (), source=SourceLoadDeclaration(None))
        with writer.db.connection() as conn:
            assert matches_publication_on(conn, published)
            assert conn.execute(select(publications.c.member_count)).one() == (0,)
            assert conn.execute(select(declarations.c.kind, declarations.c.metadata_sha256, declarations.c.edge_count)).one() == (
                "SOURCE_LOAD",
                None,
                0,
            )
            for table in (edges, adjacency, associations, obligations):
                assert conn.execute(select(table)).first() is None

    def test_snapshot_and_input_keep_distinct_roles_and_compact_bidirectional_adjacency(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, INPUT, METADATA),)
        source = SourceLoadDeclaration(METADATA, snapshot_child_sha256=CHILD, classification_input_sha256=INPUT)
        with writer.transaction() as conn:
            for i in range(5):
                receipt = writer.publish(conn, seals, _source_fields(), publication_id=f"pub-{i}", operation=f"load-{i}", source=source)
                assert matches_publication_on(conn, receipt)
            assert conn.execute(select(topology.c.revision)).scalar_one() == 1
            assert set(conn.execute(select(adjacency.c.left_sha256, adjacency.c.right_sha256, adjacency.c.revision))) == {
                (CHILD, METADATA, 1),
                (METADATA, INPUT, 1),
            }
            assert set(
                conn.execute(
                    select(declarations.c.operation_id, declarations.c.kind, declarations.c.metadata_sha256, declarations.c.edge_count)
                )
            ) == {(f"load-{i}", "SOURCE_LOAD", METADATA, 2) for i in range(5)}
            assert set(conn.execute(select(edges.c.publication_id, edges.c.role, edges.c.left_sha256, edges.c.right_sha256))) == {
                (f"pub-{i}", role, METADATA, target)
                for i in range(5)
                for role, target in (("SNAPSHOT_CHILD", CHILD), ("CLASSIFICATION_INPUT", INPUT))
            }
            page = neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=1, limit=1)
            assert not page.discrepancy and page.revision == 1
            assert page.neighbors == (PayloadNeighbor(CHILD, 1),)
            assert page.next_sha256 == CHILD
            last = neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=1, after_sha256=page.next_sha256, limit=1)
            assert last.neighbors == (PayloadNeighbor(INPUT, 1),)
            assert not last.discrepancy and last.next_sha256 is None
            for key in (CHILD, INPUT):
                reverse = neighbors_on(conn, writer.binding, sha256=key, incarnation=1)
                assert not reverse.discrepancy
                assert reverse.neighbors == (PayloadNeighbor(METADATA, 1),)
            assert not neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=2).neighbors

    def test_repeated_target_keeps_both_roles_and_one_adjacency(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        source = SourceLoadDeclaration(METADATA, snapshot_child_sha256=CHILD, classification_input_sha256=CHILD)
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, _source_fields(source_input=CHILD), source=source)
            assert matches_publication_on(conn, receipt)
            assert conn.scalars(select(declarations.c.edge_count)).all() == [2]
            assert conn.execute(select(adjacency.c.left_sha256, adjacency.c.right_sha256)).one() == (CHILD, METADATA)
            assert conn.execute(select(obligations.c.critical).where(obligations.c.sha256 == CHILD)).scalar_one() is True

    def test_no_snapshot_preserves_the_input_needed_for_classification(self, writer: _Writer) -> None:
        seals = (writer.seal(METADATA, INPUT),)
        fields = (PayloadAssociation("output_data_ref", METADATA, False), PayloadAssociation("input_data_ref", INPUT, True))
        with writer.transaction() as conn:
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, seals, fields, source=SourceLoadDeclaration(METADATA))
            published = writer.publish(conn, seals, fields, source=SourceLoadDeclaration(METADATA, classification_input_sha256=INPUT))
            assert matches_publication_on(conn, published)
            assert conn.execute(select(edges.c.role, edges.c.left_sha256, edges.c.right_sha256)).one() == (
                "CLASSIFICATION_INPUT",
                METADATA,
                INPUT,
            )

    def test_refuse_stale_seal_incomplete_endpoints_and_conflicting_identity(self, writer: _Writer) -> None:
        first = writer.seal(CHILD)
        second = writer.seal(METADATA)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        source = SourceLoadDeclaration(METADATA, snapshot_child_sha256=CHILD)
        stale = replace(first, members=(replace(first.members[0], incarnation=2),))
        with writer.transaction() as conn:
            for seals, context in (
                ((first,), fields),
                ((first, first), fields),
                ((first, second), fields[:1]),
                ((stale, second), fields),
                ((first, second), fields + fields[:1]),
                ((first, second), fields[::-1][:1]),
            ):
                with pytest.raises(PayloadLedgerError):
                    writer.publish(conn, seals, context, source=source)
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, (first, second), fields, source=SourceLoadDeclaration(METADATA, snapshot_child_sha256=INPUT))
            assert conn.execute(select(publications)).first() is None
            receipt = writer.publish(conn, (first, second), fields, source=source)
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, (first, second), fields, operation="other", source=source)
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, (first, second), fields, publication_id="other", source=source)
            assert matches_publication_on(conn, receipt)
            assert not matches_publication_on(conn, replace(receipt, owner_key="other"))

    def test_active_publication_refuses_staging_except_on_this_admission_connection(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        admission = _reserve(ledger_db, tmp_path)
        staged = _seal(ledger_db, admission, "1")
        admission = replace(admission, sealed=(staged,))
        writer = _Writer(ledger_db, admission.binding, admission.staging)
        coordinator = RunCoordinationRepository(ledger_db.engine)
        fields = (PayloadAssociation("raw_ref", CHILD, True),)
        with ledger_db.write_connection() as conn, pytest.raises(PayloadPublicationError):
            writer.publish(conn, (staged,), fields)
        initial = prepare_staging(
            admission.binding,
            admission.staging,
            publication_id="initial",
            operation_id="load",
            owner_table="rows",
            owner_key="initial-1",
            seals=(staged,),
            associations=fields,
        )
        with (
            ledger_db.write_connection() as conn,
            header_rows_on(conn, admission, initial),
            admit_run_on(conn, run_id=_RUN, admission=admission, permit=None) as result,
        ):
            _header(conn, result, permit=None)
            _seat(conn, coordinator)
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, (staged,), fields)
            with pytest.raises(PayloadPublicationError, match="stored rows"):
                publish_staging_on(
                    conn,
                    admission.binding,
                    admission.staging,
                    admission=result,
                    publication=replace(initial, header={**initial.header, "owner_key": "other"}),
                )
            receipt = publish_staging_on(conn, admission.binding, admission.staging, admission=result, publication=initial)
        with ledger_db.write_connection() as conn:
            assert matches_publication_on(conn, receipt)
            with pytest.raises(PayloadLedgerError):
                publish_staging_on(
                    conn,
                    admission.binding,
                    admission.staging,
                    admission=result,
                    publication=prepare_staging(
                        admission.binding,
                        admission.staging,
                        publication_id="late",
                        operation_id="late",
                        owner_table="rows",
                        owner_key="initial-2",
                        seals=(staged,),
                        associations=fields,
                    ),
                )

    @pytest.mark.usefixtures("skip_writes")
    def test_partial_writes_roll_back_the_whole_publication_on_caught_failure(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, INPUT, METADATA),)
        with writer.transaction() as conn:
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, seals, (PayloadAssociation("omit", CHILD, True), *_source_fields()[::2]))
            with pytest.raises(PayloadPublicationError):
                writer.publish(conn, seals, _source_fields(), source=SourceLoadDeclaration(METADATA, CHILD, INPUT))
        with writer.db.connection() as conn:
            for table in (publications, declarations, obligations, associations, edges, adjacency, topology):
                assert conn.execute(select(table)).first() is None
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, (PayloadAssociation("ok", CHILD, True), *_source_fields()[::2]))
            assert matches_publication_on(conn, receipt)

    def test_caller_controls_rollback_of_metadata_and_topology(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, INPUT, METADATA),)
        with pytest.raises(RuntimeError, match="caller rollback"), writer.transaction() as conn:
            receipt = writer.publish(conn, seals, _source_fields(), source=SourceLoadDeclaration(METADATA, CHILD, INPUT))
            assert matches_publication_on(conn, receipt)
            raise RuntimeError("caller rollback")
        with writer.db.connection() as conn:
            assert not matches_publication_on(conn, receipt)
            for table in (publications, declarations, obligations, associations, edges, adjacency, topology):
                assert conn.execute(select(table)).first() is None

    def test_caller_write_scope_and_current_binding_are_required(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD),)
        fields = (PayloadAssociation("field", CHILD, True),)
        with writer.db.engine.connect() as conn:
            with pytest.raises(PayloadLedgerError):
                writer.publish(conn, seals, fields)
            with pytest.raises(PayloadLedgerError):
                neighbors_on(conn, writer.binding, sha256=CHILD, incarnation=1)
            with pytest.raises(PayloadLedgerError):
                provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1)
            assert not conn.in_transaction()
        wrong = replace(writer, binding=replace(writer.binding, root_id="another-root"))
        with writer.transaction() as conn:
            with pytest.raises(PayloadLedgerError):
                wrong.publish(conn, seals, fields)
            with pytest.raises(PayloadLedgerError):
                neighbors_on(conn, wrong.binding, sha256=CHILD, incarnation=1)
            with pytest.raises(PayloadLedgerError):
                provenance_on(conn, wrong.binding, sha256=CHILD, incarnation=1)
            assert conn.execute(select(publications)).first() is None

    def test_neither_publication_nor_traversal_can_repair_a_missing_witness(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        with writer.transaction() as conn:
            conn.execute(topology.insert().values(namespace=writer.binding.namespace, revision=1))
            conn.execute(
                adjacency.insert().values(
                    namespace=writer.binding.namespace,
                    left_sha256=CHILD,
                    left_incarnation=1,
                    right_sha256=METADATA,
                    right_incarnation=1,
                    revision=1,
                )
            )
            for key in (CHILD, METADATA):
                page = neighbors_on(conn, writer.binding, sha256=key, incarnation=1)
                assert page.discrepancy and not page.neighbors and page.next_sha256 is None
            with pytest.raises(PayloadPublicationDiscrepancy):
                writer.publish(conn, seals, fields, source=SourceLoadDeclaration(METADATA, CHILD))
            assert conn.execute(select(publications)).first() is None
            assert conn.execute(select(edges)).first() is None

    def test_missing_adjacency_is_detected_from_either_endpoint(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        source = SourceLoadDeclaration(METADATA, CHILD)
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, fields, source=source)
            assert matches_publication_on(conn, receipt)
            now = read_landscape_decision_time(conn)
            conn.execute(
                work.insert().values(
                    work_id="early",
                    namespace=writer.binding.namespace,
                    kind="PURGE",
                    seed_sha256=CHILD,
                    seed_incarnation=1,
                    revision=1,
                    topology_revision=1,
                    state="COMPLETE",
                    planner_id="planner",
                    created_at=now,
                    cutoff=now,
                    member_count=2,
                    verified_count=2,
                    completed_at=now,
                )
            )
            conn.execute(adjacency.update().values(retired_by="early"))
            for key in (CHILD, METADATA):
                page = neighbors_on(conn, writer.binding, sha256=key, incarnation=1)
                assert page.discrepancy and not page.neighbors and page.next_sha256 is None
            assert not matches_publication_on(conn, receipt)
            with pytest.raises(PayloadPublicationDiscrepancy):
                writer.publish(conn, seals, fields, operation="other", publication_id="other", source=source)
            assert conn.scalars(select(publications.c.publication_id)).all() == ["publish"]

    def test_revision_tracks_structure_and_keyset_skips_repeated_reversed_witnesses(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA, INPUT),)
        with writer.transaction() as conn:
            original = writer.publish(conn, seals, _source_fields(), source=SourceLoadDeclaration(METADATA, CHILD, INPUT))
            assert conn.scalar(select(topology.c.revision)) == 1
            for index in range(4):
                reverse = writer.publish(
                    conn,
                    seals,
                    _source_fields(CHILD, METADATA),
                    source=SourceLoadDeclaration(CHILD, METADATA, INPUT),
                    operation=f"reverse-{index}",
                    publication_id=f"rev-{index}",
                )
                assert conn.scalar(select(topology.c.revision)) == 2
                assert matches_publication_on(conn, reverse)
            assert matches_publication_on(conn, original)
            for key in (CHILD, METADATA, INPUT):
                expected = sorted({CHILD, METADATA, INPUT} - {key})
                first = neighbors_on(conn, writer.binding, sha256=key, incarnation=1, limit=1)
                assert not first.discrepancy and first.revision == 2
                assert first.neighbors == (PayloadNeighbor(expected[0], 1),) and first.next_sha256 == expected[0]
                last = neighbors_on(conn, writer.binding, sha256=key, incarnation=1, after_sha256=first.next_sha256, limit=1)
                assert not last.discrepancy and last.revision == 2
                assert last.neighbors == (PayloadNeighbor(expected[1], 1),) and last.next_sha256 is None
                page = provenance_on(conn, writer.binding, sha256=key, incarnation=1, limit=2)
                assert not page.discrepancy and page.next_publication_id == "rev-0"
                assert page.neighbors == tuple(PayloadNeighbor(peer, 1) for peer in expected)
                page = provenance_on(
                    conn, writer.binding, sha256=key, incarnation=1, after_publication_id=page.next_publication_id, limit=2
                )
                assert not page.discrepancy and page.next_publication_id == "rev-2"
                assert page.neighbors == (
                    tuple(PayloadNeighbor(peer, 1) for peer in expected) if key == CHILD else (PayloadNeighbor(CHILD, 1),)
                )
                page = provenance_on(
                    conn, writer.binding, sha256=key, incarnation=1, after_publication_id=page.next_publication_id, limit=2
                )
                assert not page.discrepancy and page.next_publication_id is None

    def test_self_reference_has_role_evidence_but_no_reachable_neighbor(self, writer: _Writer) -> None:
        seals = (writer.seal(METADATA),)
        with writer.transaction() as conn:
            receipt = writer.publish(
                conn, seals, _source_fields(METADATA, METADATA, METADATA), source=SourceLoadDeclaration(METADATA, METADATA, METADATA)
            )
            assert matches_publication_on(conn, receipt)
            assert set(conn.scalars(select(edges.c.role))) == {"SNAPSHOT_CHILD", "CLASSIFICATION_INPUT"}
            assert conn.execute(select(adjacency)).first() is None
            page = neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=1)
            assert page.neighbors == () and not page.discrepancy and page.next_sha256 is None and page.revision == 0
            evidence = provenance_on(conn, writer.binding, sha256=METADATA, incarnation=1)
            assert not evidence.discrepancy and evidence.neighbors == ()

    def test_newly_frozen_member_blocks_a_previously_sealed_publication(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA, INPUT),)
        separate = (writer.seal(INPUT),)
        with writer.transaction() as conn:
            _freeze(conn, writer, METADATA)
        with writer.transaction() as conn:
            with pytest.raises(PayloadProtectionError):
                writer.publish(conn, seals, _source_fields(), source=SourceLoadDeclaration(METADATA, CHILD, INPUT))
            for table in (publications, declarations, obligations, associations, edges, adjacency, topology):
                assert conn.execute(select(table)).first() is None
            published = writer.publish(conn, separate, (PayloadAssociation("unrelated", INPUT, True),))
            assert matches_publication_on(conn, published)

    @pytest.mark.parametrize("missing", ["declaration", "edge", "association", "role"])
    def test_provenance_checks_each_publication_even_when_a_second_witness_survives(self, writer: _Writer, missing: str) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        with writer.transaction() as conn:
            valid = writer.publish(conn, seals, fields, operation="a", publication_id="a", source=SourceLoadDeclaration(METADATA, CHILD))
            # Plant a second publication with exactly one piece of evidence omitted or changed.
            incomplete = replace(valid, publication_id="b", operation_id="b", owner_key="b")
            old = conn.execute(select(publications)).mappings().one()
            conn.execute(
                publications.insert().values(
                    {**old, "publication_id": "b", "operation_id": "b", "owner_key": "b", "manifest_hash": incomplete.manifest_hash}
                )
            )
            for member in conn.execute(select(obligations)).mappings().all():
                conn.execute(obligations.insert().values({**member, "publication_id": "b"}))
            for field in conn.execute(select(associations)).mappings().all():
                if missing != "association" or field["field_name"] != "source_snapshot_ref":
                    conn.execute(associations.insert().values({**field, "publication_id": "b"}))
            if missing != "declaration":
                declaration = conn.execute(select(declarations)).mappings().one()
                conn.execute(declarations.insert().values({**declaration, "publication_id": "b", "operation_id": "b"}))
                if missing != "edge":
                    edge = conn.execute(select(edges)).mappings().one()
                    role = "CLASSIFICATION_INPUT" if missing == "role" else edge["role"]
                    conn.execute(edges.insert().values({**edge, "publication_id": "b", "role": role}))
            assert matches_publication_on(conn, valid)
            assert not matches_publication_on(conn, incomplete)
            for key in (CHILD, METADATA):
                assert not neighbors_on(conn, writer.binding, sha256=key, incarnation=1).discrepancy
                first = provenance_on(conn, writer.binding, sha256=key, incarnation=1, limit=1)
                assert not first.discrepancy and first.next_publication_id == "a"
                second = provenance_on(conn, writer.binding, sha256=key, incarnation=1, limit=1, after_publication_id="a")
                assert second.discrepancy
                assert provenance_on(conn, writer.binding, sha256=key, incarnation=1).discrepancy

    def test_independent_source_field_detects_absent_edges_and_adjacency(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("other", CHILD, True))
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, fields, source=SourceLoadDeclaration(METADATA))
            assert matches_publication_on(conn, receipt)
            assert not provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1).discrepancy
            conn.execute(
                associations.insert().values(
                    publication_id=receipt.publication_id,
                    namespace=writer.binding.namespace,
                    field_name="source_snapshot_ref",
                    sha256=CHILD,
                    incarnation=1,
                    critical=True,
                )
            )
            for key in (CHILD, METADATA):
                page = neighbors_on(conn, writer.binding, sha256=key, incarnation=1)
                assert not page.neighbors and not page.discrepancy
                assert provenance_on(conn, writer.binding, sha256=key, incarnation=1).discrepancy
            assert not matches_publication_on(conn, receipt)

    @pytest.mark.parametrize("retired", [METADATA, CHILD], ids=["left", "right"])
    def test_unsettled_retirement_keeps_an_indexed_witness_through_reuse(self, writer: _Writer, tmp_path: Path, retired: str) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        source = SourceLoadDeclaration(METADATA, CHILD)
        holder = writer.authority.holder
        with writer.transaction() as conn:
            first = writer.publish(conn, seals, fields, source=source)
            conn.execute(
                retirements.insert().values(
                    retirement_id="due",
                    namespace=writer.binding.namespace,
                    kind=holder.kind,
                    holder_id=holder.holder_id,
                    generation=holder.generation,
                    sha256=retired,
                    incarnation=1,
                    critical=True,
                    decision_hash="e" * 64,
                    retired_at=read_landscape_decision_time(conn),
                    state="DUE",
                    revision=1,
                )
            )
            conn.execute(claims.update().where(claims.c.sha256 == retired).values(retirement_id="due", protection_ended_by="due"))
            conn.execute(acquisitions.update().where(acquisitions.c.sha256 == retired).values(protection_ended_by="due"))
            assert not matches_publication_on(conn, first)
            assert provenance_on(conn, writer.binding, sha256=retired, incarnation=1).discrepancy
            with pytest.raises(PayloadLedgerError):
                writer.publish(conn, seals, fields, publication_id="late", operation="late", source=source)
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == _RUN).values(payloads_purged_at=read_landscape_decision_time(conn))
            )
            conn.execute(associations.update().where(associations.c.sha256 == retired).values(retirement_id="due"))
            conn.execute(obligations.update().where(obligations.c.sha256 == retired).values(retirement_id="due"))
            if retired == METADATA:
                assert provenance_on(conn, writer.binding, sha256=retired, incarnation=1).discrepancy
                conn.execute(edges.update().values(retirement_id="due"))
            page = neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=1)
            assert not page.discrepancy and page.neighbors == (PayloadNeighbor(CHILD, 1),)
            for key in (CHILD, METADATA):
                assert not provenance_on(conn, writer.binding, sha256=key, incarnation=1).discrepancy
        other = _active_writer(writer.db, tmp_path, "remaining-run")
        newer = other.seal(CHILD, METADATA)
        with other.transaction() as conn:
            second = other.publish(conn, (newer,), fields, operation="repeat", publication_id="again", source=source)
            assert matches_publication_on(conn, second)
            assert conn.scalars(select(topology.c.revision)).all() == [1]
            original_edge = "due" if retired == METADATA else None
            assert set(conn.execute(select(edges.c.publication_id, edges.c.retirement_id))) == {("publish", original_edge), ("again", None)}

    @pytest.mark.parametrize(
        "fault",
        ["stale-seal", "unknown-attempt", "frozen", "operation-taken", "prior-incomplete", "page-prior-incomplete", "page-prior-owner"],
    )
    def test_one_wrong_record_of_a_page_is_refused_like_a_single_publication(self, writer: _Writer, fault: str) -> None:
        digests = tuple(f"{number:064x}" for number in range(100))
        seals = tuple(writer.seal(digest) for digest in digests)

        def entry(index: int, seal: SealedAttempt) -> tuple[PublicationReceipt, tuple[SealedAttempt, ...]]:
            receipt = prepare_receipt(
                writer.binding,
                writer.authority,
                publication_id=f"publication-{index}",
                operation_id=f"operation-{index}",
                owner_table="rows",
                owner_key=str(index),
                seals=(seal,),
                associations=(PayloadAssociation("data", digests[index], False),),
                source_load=None,
            )
            return receipt, (seal,)

        whole = tuple(entry(index, seal) for index, seal in enumerate(seals))
        for position in (0, 49, 99):
            with pytest.raises(RuntimeError, match="undo"), writer.transaction() as conn:
                receipt, held = whole[position]
                if fault == "stale-seal":
                    receipt, held = entry(position, replace(held[0], members=(replace(held[0].members[0], incarnation=2),)))
                elif fault == "unknown-attempt":
                    receipt, held = entry(position, replace(held[0], attempt_id=uuid4().hex))
                elif fault == "frozen":
                    _freeze(conn, writer, digests[position])
                elif fault == "operation-taken":
                    writer.publish(conn, held, receipt.associations, operation=receipt.operation_id, publication_id="another")
                else:
                    if fault.startswith("page-prior"):
                        publish_receipt_page_on(conn, writer.binding, writer.authority, whole)
                    else:
                        writer.publish(
                            conn, held, receipt.associations, operation=receipt.operation_id, publication_id=receipt.publication_id
                        )
                    table, change = (publications, "update") if fault == "page-prior-owner" else (declarations, "delete")
                    drop = f"DROP TRIGGER trg_{table.name}_{change}"
                    conn.exec_driver_sql(drop if conn.dialect.name == "sqlite" else f"{drop} ON {table.name}")
                    damaged = table.c.publication_id == receipt.publication_id
                    conn.execute(
                        table.update().where(damaged).values(owner_key="x") if change == "update" else table.delete().where(damaged)
                    )
                before = conn.scalars(select(publications.c.publication_id)).all()
                with pytest.raises(PayloadLedgerError) as single:
                    writer.publish(conn, held, receipt.associations, operation=receipt.operation_id, publication_id=receipt.publication_id)
                page = (*whole[:position], (receipt, held), *whole[position + 1 :])
                with pytest.raises(PayloadLedgerError) as paged:
                    publish_receipt_page_on(conn, writer.binding, writer.authority, page)
                assert (type(paged.value), str(paged.value)) == (type(single.value), str(single.value))
                assert conn.scalars(select(publications.c.publication_id)).all() == before
                raise RuntimeError("undo")
        with writer.transaction() as conn:
            publish_receipt_page_on(conn, writer.binding, writer.authority, whole)
            # A page may repeat what an earlier one recorded, and adds only what is new.
            publish_receipt_page_on(conn, writer.binding, writer.authority, whole)
        with writer.db.connection() as conn:
            assert all(matches_publication_on(conn, receipt) for receipt, _ in whole)
            assert len(conn.scalars(select(publications.c.publication_id)).all()) == len(whole)

    def test_a_page_refuses_repeated_unbounded_and_altered_receipts(self, writer: _Writer) -> None:
        seal = writer.seal(CHILD)
        fields = (PayloadAssociation("data", CHILD, False),)
        with writer.transaction() as conn, pytest.raises(RuntimeError, match="undo"), conn.begin_nested():
            receipt = writer.publish(conn, (seal,), fields)
            raise RuntimeError("undo")

        def named(name: str) -> tuple[PublicationReceipt, tuple[SealedAttempt, ...]]:
            return replace(receipt, publication_id=name, operation_id=name), (seal,)

        one, two = named("one"), named("two")
        for page in (
            (),
            (one, one),
            (one, (replace(two[0], operation_id="one"), two[1])),
            tuple(named(str(number)) for number in range(101)),
        ):
            with writer.transaction() as conn, pytest.raises(PayloadPublicationError, match="bounded page of distinct publications"):
                publish_receipt_page_on(conn, writer.binding, writer.authority, page)
        altered = replace(two[0], obligations=(replace(two[0].obligations[0], critical=True),))
        with writer.transaction() as conn, pytest.raises(PayloadPublicationError, match="Unexpected RUN publication receipt"):
            publish_receipt_page_on(conn, writer.binding, writer.authority, (one, (altered, two[1])))
        with writer.db.connection() as conn:
            assert conn.execute(select(publications)).first() is None

    def test_many_fields_share_one_exact_obligation(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD),)
        fields = tuple(PayloadAssociation(f"fields.{i}", CHILD, i == 100) for i in range(110))
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, fields)
            assert matches_publication_on(conn, receipt)
            assert conn.scalars(select(obligations.c.critical)).all() == [True]
            assert len(conn.execute(select(associations)).all()) == len(fields)
            assert not provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1).discrepancy

    def test_marked_run_retains_prior_receipt_but_forbids_new_or_retried_publication(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD),)
        fields = (PayloadAssociation("raw_ref", CHILD, True),)
        with writer.transaction() as conn:
            receipt = writer.publish(conn, seals, fields)
        with writer.transaction() as conn:
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == _RUN).values(payloads_purged_at=read_landscape_decision_time(conn))
            )
        with writer.transaction() as conn:
            assert matches_publication_on(conn, receipt)
            with pytest.raises(PayloadAuthorityError, match="unmarked"):
                writer.publish(conn, seals, fields)
            with pytest.raises(PayloadAuthorityError, match="unmarked"):
                writer.publish(conn, seals, fields, publication_id="new", operation="new")
            assert conn.scalars(select(publications.c.publication_id)).all() == [receipt.publication_id]

    def test_compact_discovery_seeks_over_repeated_provenance(self, writer: _Writer) -> None:
        seals = (writer.seal(CHILD, METADATA),)
        source = SourceLoadDeclaration(METADATA, CHILD)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        with record_statement_binds() as control:
            assert control.executions == 0
        probes = []
        for start, end in ((0, 1), (1, 8)):
            with writer.transaction() as conn:
                for index in range(start, end):
                    writer.publish(conn, seals, fields, publication_id=f"pub-{index}", operation=f"load-{index}", source=source)
                assert len(conn.scalars(select(edges.c.publication_id)).all()) == end
            with record_statement_binds() as observations, writer.transaction() as conn:
                page = neighbors_on(conn, writer.binding, sha256=METADATA, incarnation=1, limit=1)
                assert not page.discrepancy and page.next_sha256 is None
                assert page.neighbors == (PayloadNeighbor(CHILD, 1),)
            assert observations.max_binds > 0 and observations.executions > 0
            probes.append((observations.executions, observations.max_binds))
        assert probes[0] == probes[1]

    @pytest.mark.parametrize("skew", ["missing", "critical-raised", "critical-lowered", "partial-retirement"])
    def test_each_plain_obligation_requires_its_field_evidence_and_aggregate_grade(self, writer: _Writer, skew: str) -> None:
        seals = (writer.seal(CHILD),)
        critical = skew != "critical-raised"
        fields = (PayloadAssociation("raw", CHILD, False), PayloadAssociation("attachment", CHILD, critical))
        with writer.transaction() as conn:
            original = writer.publish(conn, seals, fields, operation="a", publication_id="a")
            expected = replace(original, publication_id="b", operation_id="b", owner_key="b")
            assert not provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1).discrepancy
            # Seed a second publication on the same claim. Its own fields have
            # to support its own obligation, independent of the first one.
            header = conn.execute(select(publications)).mappings().one()
            member = conn.execute(select(obligations)).mappings().one()
            declaration = conn.execute(select(declarations)).mappings().one()
            conn.execute(
                publications.insert().values(
                    {**header, "publication_id": "b", "operation_id": "b", "owner_key": "b", "manifest_hash": expected.manifest_hash}
                )
            )
            conn.execute(obligations.insert().values({**member, "publication_id": "b"}))
            conn.execute(declarations.insert().values({**declaration, "publication_id": "b", "operation_id": "b"}))
            if skew == "partial-retirement":
                holder = writer.authority.holder
                conn.execute(
                    retirements.insert().values(
                        retirement_id="partial",
                        namespace=writer.binding.namespace,
                        kind=holder.kind,
                        holder_id=holder.holder_id,
                        generation=holder.generation,
                        sha256=CHILD,
                        incarnation=1,
                        critical=True,
                        decision_hash="a" * 64,
                        retired_at=read_landscape_decision_time(conn),
                        state="DUE",
                        revision=1,
                    )
                )
            if skew != "missing":
                for field in conn.execute(select(associations)).mappings().all():
                    recorded = field["critical"]
                    retired = None
                    if skew == "partial-retirement" and field["field_name"] == "raw":
                        retired = "partial"
                    if skew != "partial-retirement" and field["field_name"] == "attachment":
                        recorded = not critical
                    conn.execute(
                        associations.insert().values({**field, "publication_id": "b", "critical": recorded, "retirement_id": retired})
                    )
            first = provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1, limit=1)
            assert not first.discrepancy and first.next_publication_id == "a"
            assert not matches_publication_on(conn, expected)
            assert provenance_on(conn, writer.binding, sha256=CHILD, incarnation=1, after_publication_id="a").discrepancy


class TestSQLitePublication(PublicationCases):
    """Exercise the contract on a file-backed SQLite database."""

    def test_many_member_obligation_pages_respect_the_connection_limit(self, writer: _Writer) -> None:
        digests = tuple(f"{number:064x}" for number in range(101))
        seals = (writer.seal(*digests),)
        fields = tuple(PayloadAssociation("embedded.members", digest, False) for digest in digests)
        with writer.transaction() as conn:
            # Keep the dialect's default. A connection may have a lower native
            # ceiling than the driver's advertised maximum for batched writes.
            sqlite = conn.connection.driver_connection
            assert isinstance(sqlite, SQLiteConnection)
            original = sqlite.setlimit(SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            try:
                assert sqlite.getlimit(SQLITE_LIMIT_VARIABLE_NUMBER) == 999
                published = writer.publish(conn, seals, fields)
            finally:
                sqlite.setlimit(SQLITE_LIMIT_VARIABLE_NUMBER, original)
        with writer.db.connection() as conn:
            assert matches_publication_on(conn, published)
            assert set(conn.scalars(select(obligations.c.sha256))) == set(digests)
            assert set(conn.scalars(select(associations.c.sha256))) == set(digests)
