"""S2/N16 proof of independent Landscape replay and retirement attribution."""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import Column, Connection, MetaData, String, Table, Text, select

from elspeth.contracts import CallStatus, CallType, Determinism, NodeStateStatus, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import AuditOnlyAdmission
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadHolderKind, PayloadLedgerError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.reproducibility import (
    _REPLAY_ONLY_DETERMINISM,
    _replay_critical_deleted_ref_query,
    _replay_critical_response_query,
)
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import calls_table as calls
from elspeth.core.landscape.schema import metadata
from elspeth.core.landscape.schema import node_states_table as states
from elspeth.core.landscape.schema import nodes_table as nodes
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import rows_table as rows
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.landscape.schema import tokens_table as tokens
from elspeth.core.payload_ledger.admission import admit_run_on
from elspeth.core.payload_ledger.discrepancy import matches_discrepancy_on, record_discrepancy_on
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.protection import MismatchKind
from elspeth.core.payload_ledger.provisioning import provision_share_root
from elspeth.core.payload_ledger.retirement import (
    PayloadRetirementContradiction,
    PayloadRetirementError,
    PayloadRetirementQuarantined,
    confirm_contradiction_on,
    lock_retirement_on,
    retire_on,
    retirement_page_on,
)
from elspeth.core.payload_ledger.semantics import FieldRole, classify_landscape_fields, iter_attributions_on, require_complete_on
from tests.fixtures.landscape import make_factory
from tests.unit.architecture.payload_purge_sites import OTHER_TEXT
from tests.unit.core.payload_ledger.test_admission import _header, _seat
from tests.unit.core.payload_ledger.test_grants import _SNAPSHOT, _accounted_grant
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_retirement import X, Y, _finish, _retire, _retired_stage, _writer
from tests.unit.core.payload_ledger.test_runtime import promoted, staged


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@contextmanager
def _snapshot(db: LandscapeDB) -> Iterator[Connection]:
    with db.engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        with conn.begin():
            yield conn


def test_live_landscape_classification_preserves_width_and_interpretation() -> None:
    fields = classify_landscape_fields(metadata, other_text=OTHER_TEXT)
    assert fields["rows.source_data_ref"].width == 256
    assert fields["tokens.token_data_ref"].width == 64
    assert fields["calls.response_ref"].role is FieldRole.RESPONSE
    assert fields["calls.request_ref"].role is FieldRole.REQUEST
    assert fields["coalesce_effects.expected_token_data_ref"].role is FieldRole.COALESCE
    assert fields["sink_effect_members.payload_hash"].role is FieldRole.SINK_MEMBER
    assert fields["audit_export_snapshot_chunks.content_ref"].role is FieldRole.EXPORT
    assert fields["payload_associations.sha256"].role is FieldRole.LEDGER
    assert fields["node_states.success_reason_json"].role is FieldRole.ENVELOPE
    assert fields["artifacts.idempotency_key"].role is FieldRole.OTHER
    assert fields["artifacts.idempotency_key"].width == 256
    assert fields["runs.settings_json"].width is None


@pytest.mark.parametrize("mutant", ["extra-text", "extra-wide", "lost", "duplicate", "width"])
def test_registry_refuses_unreviewed_columns(mutant: str) -> None:
    model = MetaData()
    for table in metadata.tables.values():
        table.to_metadata(model)
    other = dict(OTHER_TEXT)
    if mutant == "lost":
        del other["runs"]
    elif mutant == "duplicate":
        other["calls"] = (*other["calls"], "response_ref")
    elif mutant == "width":
        model.tables["rows"].c.source_data_ref.type = String(64)
    else:
        Table("new", model, Column("unreviewed", Text() if mutant == "extra-text" else String(256)))
    with pytest.raises(PayloadLedgerError):
        classify_landscape_fields(model, other_text=other)


def _source(writer: _Writer, determinism: Determinism) -> None:
    token = writer.authority.token
    assert token is not None
    make_factory(writer.db).data_flow.register_node(
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source",
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        determinism=determinism,
        coordination_token=token,
    )


def _row(conn: Connection, run_id: str, name: str, ref: str, *, index: int = 0) -> None:
    conn.execute(
        rows.insert().values(
            run_id=run_id,
            row_id=name,
            source_node_id="source",
            row_index=index,
            source_row_index=index,
            ingest_sequence=index,
            source_data_hash=X,
            source_data_ref=ref,
            created_at=read_landscape_decision_time(conn),
        )
    )


def _sources(writer: _Writer, *, hashed: bool) -> None:
    """One digest on six grade-bearing fields plus both requests."""
    run_id = writer.authority.holder.holder_id
    ref_hash = X if hashed else None
    with writer.transaction() as conn:
        now = read_landscape_decision_time(conn)
        _row(conn, run_id, f"{run_id}-row", X)
        conn.execute(
            tokens.insert().values(token_id=f"{run_id}-token", row_id=f"{run_id}-row", run_id=run_id, token_data_ref=X, created_at=now)
        )
        conn.execute(
            states.insert().values(
                state_id=f"{run_id}-state",
                token_id=f"{run_id}-token",
                run_id=run_id,
                node_id="source",
                step_index=0,
                attempt=0,
                claim_first_attempt=0,
                status=NodeStateStatus.COMPLETED,
                input_hash=Y,
                output_hash=X,
                started_at=now,
            )
        )
        conn.execute(
            operations.insert().values(
                operation_id=f"{run_id}-op",
                run_id=run_id,
                node_id="source",
                operation_type="source_load",
                status="completed",
                started_at=now,
                input_data_ref=X,
                input_data_hash=ref_hash,
                output_data_ref=X,
                output_data_hash=ref_hash,
            )
        )
        for state in (True, False):
            conn.execute(
                calls.insert().values(
                    call_id=f"{run_id}-call-{state}",
                    state_id=f"{run_id}-state" if state else None,
                    operation_id=None if state else f"{run_id}-op",
                    call_index=0,
                    call_type=CallType.HTTP,
                    status=CallStatus.SUCCESS,
                    request_hash=X,
                    request_ref=X,
                    response_hash=ref_hash,
                    response_ref=X,
                    created_at=now,
                )
            )


class SemanticCases:
    @pytest.mark.parametrize("status", ["unknown-run-state", "running", "completed"])
    def test_corrupt_lifecycle_stops_retirement_even_for_an_empty_run(self, ledger_db: LandscapeDB, tmp_path: Path, status: str) -> None:
        context = staged(ledger_db, tmp_path, run_id="primary")
        promoted(context)
        binding = context.admission.binding
        with _snapshot(ledger_db) as conn:
            require_complete_on(conn, binding)
        with ledger_db.write_connection() as conn:
            completed = read_landscape_decision_time(conn) if status == "running" else None
            conn.execute(runs.update().where(runs.c.run_id == "primary").values(status=status, completed_at=completed))
        with _snapshot(ledger_db) as conn, pytest.raises(AuditIntegrityError, match=r"Invalid run status|completed_at"):
            require_complete_on(conn, binding)

    def test_pre_group_contradiction_rechecks_owner_and_preserves_witness(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
    ) -> None:
        stage = _retired_stage(ledger_db, tmp_path)
        binding = stage.binding
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
            assert conn.execute(digests.update().where(digests.c.sha256 == X).values(protection_hint=1)).rowcount == 1
        with pytest.raises(PayloadRetirementError) as rejected, ledger_db.write_connection() as conn:
            retire_on(conn, binding, candidate, retirement_id="blocked", actor_id="test")
        refusal = rejected.value
        assert isinstance(refusal, PayloadRetirementContradiction)
        assert refusal.candidate == candidate
        diagnostic = refusal.diagnostic
        assert diagnostic.witness.kind is MismatchKind.FALSE_POSITIVE
        with ledger_db.write_connection() as conn:
            lock_retirement_on(conn, binding, candidate)
            with conn.begin_nested() as temporary:
                conn.execute(digests.update().values(protection_hint=0))
                with pytest.raises(PayloadRetirementError):
                    confirm_contradiction_on(conn, binding, refusal)
                temporary.rollback()
            assert confirm_contradiction_on(conn, binding, refusal) == diagnostic
            record = partial(
                record_discrepancy_on,
                conn,
                binding,
                sha256=X,
                incarnation=1,
                operation_id="blocked",
                reason=diagnostic.reason,
                actor_id="test",
            )
            with pytest.raises(PayloadLedgerError):
                record()
            identity = record(diagnostic=diagnostic)
        with ledger_db.read_only_connection() as conn:
            assert matches_discrepancy_on(
                conn,
                binding,
                original_event_id=identity,
                sha256=X,
                incarnation=1,
                operation_id="blocked",
                reason=diagnostic.reason,
                actor_id="test",
                diagnostic=diagnostic,
            )
            evidence = json.loads(conn.execute(select(events.c.evidence_json).where(events.c.event_id == identity)).scalar_one())
            assert evidence["retirement"] == {
                "kind": "RUN",
                "holder_id": candidate.holder.holder_id,
                "generation": candidate.holder.generation,
                "reservation_id": candidate.reservation_id,
            }
            assert evidence["witness"] == {"kind": "false_positive", "source": "digest", "source_id": X, "expected": 0, "observed": 1}
            assert conn.scalars(select(quarantine.c.original_event_id)).all() == [identity]
            assert conn.scalar(select(receipts.c.retirement_id)) is None
        with pytest.raises(PayloadRetirementError) as prior, ledger_db.write_connection() as conn:
            retire_on(conn, binding, candidate, retirement_id="again", actor_id="test")
        assert isinstance(prior.value, PayloadRetirementQuarantined)

    @pytest.mark.parametrize("determinism", [Determinism.DETERMINISTIC, Determinism.IO_READ])
    def test_real_operations_and_both_call_fields_survive_partial_retirement(
        self, ledger_db: LandscapeDB, tmp_path: Path, determinism: Determinism
    ) -> None:
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        store = context.activate(token=leader)
        writer = _Writer(ledger_db, store.binding, store.authority)
        _source(writer, determinism)
        execution = make_factory(ledger_db, payload_store=store).execution
        shared = {"source_plugin": "csv"}
        operation = execution.begin_operation("source", "source_load", coordination_token=leader, input_data=shared)
        call = execution.record_operation_call(
            operation.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"request": "body"}),
            RawCallPayload(shared),
            coordination_token=leader,
        )
        execution.complete_operation(
            operation.operation_id,
            "completed",
            coordination_token=leader,
            output_data=shared,
            duration_ms=0.125,
        )
        assert call.response_ref == stable_hash(shared)
        assert call.request_ref is not None and call.request_ref != call.response_ref
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            require_complete_on(conn, writer.binding)
            candidates = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        assert {item.sha256 for item in candidates} == {call.request_ref, call.response_ref}
        request = next(item for item in candidates if item.sha256 == call.request_ref)
        response = next(item for item in candidates if item.sha256 == call.response_ref)
        assert not _retire(writer, request, retirement_id="request").critical
        with _snapshot(ledger_db) as conn:
            require_complete_on(conn, writer.binding)
            assert not tuple(iter_attributions_on(conn, writer.binding, sha256=request.sha256))
            (field,) = iter_attributions_on(conn, writer.binding, sha256=response.sha256)
            assert field.critical is (determinism is Determinism.IO_READ)
        assert _retire(writer, response, retirement_id="response").critical == field.critical
        with _snapshot(ledger_db) as conn:
            require_complete_on(conn, writer.binding)
            assert not tuple(iter_attributions_on(conn, writer.binding, sha256=response.sha256))

    @pytest.mark.parametrize("critical_first", [False, True])
    def test_retirement_reconciliation_attribution_is_consistent(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
        critical_first: bool,
    ) -> None:
        source = staged(ledger_db, tmp_path, run_id="source")
        x = source.store.store_as(b"shared", field_name="initial", critical=critical_first)
        y = source.store.store_as(b"sibling", field_name="distinct", critical=False)
        active = source.activate(token=promoted(source))
        writer = _Writer(ledger_db, active.binding, active.authority)
        assert active.store(b"shared") == x
        publication = active.prepare(
            (PayloadAssociation("embedded", x, not critical_first),),
            operation_id="test-publication",
            publication_id="embedded",
            owner_table="rows",
            owner_key="selected",
        )
        with writer.transaction() as conn:
            publication.publish_on(conn)
        other = staged(ledger_db, tmp_path, run_id="other")
        assert other.store.store_as(b"shared", field_name="independent", critical=False) == x
        promoted(other)
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            candidates = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        assert {item.sha256 for item in candidates} == {x, y}
        selected = next(item for item in candidates if item.sha256 == x)
        with _snapshot(ledger_db) as snapshot, ThreadPoolExecutor(max_workers=1) as workers:
            require_complete_on(snapshot, writer.binding)
            before = tuple(iter_attributions_on(snapshot, writer.binding, sha256=x))
            assert {(item.holder.holder_id, item.critical) for item in before} == {("source", True), ("other", False)}
            receipt = workers.submit(_retire, writer, selected).result(timeout=20)
            assert receipt.critical
            require_complete_on(snapshot, writer.binding)
            assert tuple(iter_attributions_on(snapshot, writer.binding, sha256=x, include_history=True)) == before
        with _snapshot(ledger_db) as snapshot:
            require_complete_on(snapshot, writer.binding)
            (current,) = iter_attributions_on(snapshot, writer.binding, sha256=x)
            assert current.holder.holder_id == "other" and not current.critical
            (sibling,) = iter_attributions_on(snapshot, writer.binding, sha256=y)
            assert sibling.holder == writer.authority.holder and sibling.retirement_id is None
            history = tuple(iter_attributions_on(snapshot, writer.binding, sha256=x, include_history=True))
            assert {(item.holder.holder_id, item.retirement_id) for item in history} == {("source", receipt.retirement_id), ("other", None)}

    def test_attribution_scopes_namespace_and_holder_kind(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, run_id="same")
        digest = context.store.store_as(_SNAPSHOT, field_name="artifact", critical=False)
        promoted(context)
        parent = context.admission.binding
        shares = provision_share_root(ledger_db, parent)
        _accounted_grant(ShareGrants(ledger_db, parent), "same")
        _accounted_grant(ShareGrants(ledger_db, shares), "other")
        with _snapshot(ledger_db) as conn:
            assert {(a.holder.kind, a.holder.holder_id, a.critical) for a in iter_attributions_on(conn, parent, sha256=digest)} == {
                (PayloadHolderKind.RUN, "same", False),
                (PayloadHolderKind.SHARE, "same", True),
            }
            (distinct,) = iter_attributions_on(conn, shares, sha256=digest)
            assert distinct.holder.holder_id == "other" and distinct.namespace == shares.namespace
            with pytest.raises(PayloadLedgerError):
                tuple(iter_attributions_on(conn, parent, sha256=digest.upper()))

    def test_attribution_distinguishes_reused_staging_generations(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        old = staged(ledger_db, tmp_path)
        digest = old.store.store(b"shared")
        old.retire_staging()
        binding = old.admission.binding
        new = staged(ledger_db, tmp_path)
        assert new.store.store(b"shared") == digest
        with ledger_db.write_connection() as conn:
            (first,) = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
            retire_on(conn, binding, first, retirement_id="first", actor_id="test")
        with _snapshot(ledger_db) as conn:
            (current,) = iter_attributions_on(conn, binding, sha256=digest)
            assert current.holder.generation == 2
            assert {
                (item.holder.generation, item.retirement_id)
                for item in iter_attributions_on(
                    conn,
                    binding,
                    sha256=digest,
                    include_history=True,
                )
            } == {(1, "first"), (2, None)}

    def test_attribution_requires_the_frozen_retirement_decision(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _retired_stage(ledger_db, tmp_path)
        binding = stage.binding
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, binding, cutoff=read_landscape_decision_time(conn))
            with conn.begin_nested() as original:
                retire_on(conn, binding, candidate, retirement_id="stage", actor_id="test")
                decision = dict(conn.execute(select(receipts)).mappings().one())
                original.rollback()
            # A receipt without the matching audit event cannot prove the decision.
            conn.execute(receipts.insert().values(decision))
        with _snapshot(ledger_db) as conn:
            assert not tuple(iter_attributions_on(conn, binding, sha256=X))
            with pytest.raises(PayloadLedgerError, match="retirement decision"):
                tuple(iter_attributions_on(conn, binding, sha256=X, include_history=True))

    def test_cancelled_stage_has_exact_disposition_without_a_runnable_header(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = _retired_stage(ledger_db, tmp_path, cancelled=True)
        with _snapshot(ledger_db) as conn:
            require_complete_on(conn, stage.binding)

    @pytest.mark.parametrize("mutant", ["unbound", "missing-publication", "missing-row", "invalid-digest", "foreign-binding"])
    def test_complete_header_required_even_on_current_schema(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
        mutant: str,
    ) -> None:
        context = staged(ledger_db, tmp_path, run_id="primary")
        promoted(context)
        binding = context.admission.binding
        with (
            ledger_db.write_connection() as conn,
            admit_run_on(conn, run_id="empty", admission=AuditOnlyAdmission(), permit=None) as result,
        ):
            _header(conn, result, run_id="empty", permit=None)
            _seat(conn, RunCoordinationRepository(ledger_db.engine), run_id="empty")
        with _snapshot(ledger_db) as conn:
            require_complete_on(conn, binding)
        with ledger_db.write_connection() as conn:
            require_complete_on(conn, binding)
        if mutant == "unbound":
            with ledger_db.write_connection() as conn:
                _header(conn, None, permit=None, run_id="unbound")
        elif mutant == "missing-publication":
            _writer(ledger_db, tmp_path, "missing")
        elif mutant == "foreign-binding":
            binding = replace(binding, root_id="1" * 32)
        else:
            secondary = staged(ledger_db, tmp_path, run_id="secondary")
            token = promoted(secondary)
            writer = _Writer(ledger_db, binding, secondary.activate(token=token).authority)
            _source(writer, Determinism.IO_READ)
            with writer.transaction() as conn:
                _row(conn, "secondary", "unpublished", X if mutant == "missing-row" else "A" * 64)
        with _snapshot(ledger_db) as conn, pytest.raises(PayloadLedgerError):
            require_complete_on(conn, binding)

    @pytest.mark.parametrize(
        ("determinism", "hashed"),
        [
            (Determinism.EXTERNAL_CALL, True),
            (Determinism.IO_WRITE, False),
            (Determinism.SEEDED, True),
        ],
    )
    def test_gate_semantic_registry_and_query_sources(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
        determinism: Determinism,
        hashed: bool,
    ) -> None:
        current = _writer(ledger_db, tmp_path)
        other = _writer(ledger_db, tmp_path, "other")
        _source(current, determinism)
        _source(other, Determinism.IO_READ)
        _sources(current, hashed=hashed)
        _sources(other, hashed=True)
        expected_calls = (
            {
                ("run-call-True", "calls", "response_ref", X),
                ("run-call-False", "calls", "response_ref", X),
            }
            if hashed and determinism != Determinism.SEEDED
            else set()
        )
        expected_grade = (
            {
                ("run-row", "rows", "source_data_ref", X),
                ("run-token", "tokens", "token_data_ref", X),
            }
            if determinism != Determinism.SEEDED
            else set()
        )
        if expected_calls:
            expected_grade.update(expected_calls)
            expected_grade.update(
                {
                    ("run-op", "operations", "input_data_ref", X),
                    ("run-op", "operations", "output_data_ref", X),
                }
            )
        with ledger_db.read_only_connection() as conn:
            for digest in (X, Y):
                responses = _replay_critical_response_query(
                    run_id="run",
                    non_reproducible_values=_REPLAY_ONLY_DETERMINISM,
                    response_ref_condition=calls.c.response_ref == digest,
                )
                grade = _replay_critical_deleted_ref_query(
                    run_id="run",
                    non_reproducible_values=_REPLAY_ONLY_DETERMINISM,
                    deleted_refs=(digest,),
                )
                assert set(conn.execute(responses).tuples()) == (expected_calls if digest == X else set())
                assert set(conn.execute(grade).tuples()) == (expected_grade if digest == X else set())

    @pytest.mark.parametrize("mutant", ["different-row", "different-role", "wrong-flag", "deterministic"])
    def test_retirement_requires_the_actual_field_not_an_unrelated_critical_sibling(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
        mutant: str,
    ) -> None:
        writer = _writer(ledger_db, tmp_path)
        _source(writer, Determinism.DETERMINISTIC if mutant == "deterministic" else Determinism.IO_READ)
        seal = writer.seal(X)
        with writer.transaction() as conn:
            _row(conn, "run", "source-row", X)
            writer.publish(
                conn,
                (seal,),
                (
                    PayloadAssociation("input_data_ref" if mutant == "different-role" else "source_data_ref", X, mutant != "wrong-flag"),
                    PayloadAssociation("embedded", X, True),
                ),
                operation="other-row" if mutant == "different-row" else "source-row",
            )
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        with pytest.raises(PayloadRetirementError, match="replay-critical") as rejected:
            _retire(writer, candidate)
        assert isinstance(rejected.value, PayloadRetirementContradiction)
        assert rejected.value.diagnostic.witness.field_name == "source_data_ref"
        assert rejected.value.diagnostic.witness.kind == (
            MismatchKind.CRITICAL if mutant in {"wrong-flag", "deterministic"} else MismatchKind.MISSING_ASSOCIATION
        )
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(receipts.c.retirement_id)) is None
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None

    def test_retirement_refuses_a_damaged_node_determinism(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        writer = _writer(ledger_db, tmp_path)
        _source(writer, Determinism.IO_READ)
        seal = writer.seal(X)
        with writer.transaction() as conn:
            _row(conn, "run", "source-row", X)
            writer.publish(conn, (seal,), (PayloadAssociation("source_data_ref", X, True),), operation="source-row")
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
            assert conn.execute(nodes.update().where(nodes.c.run_id == "run").values(determinism="tampered")).rowcount == 1
        with pytest.raises(AuditIntegrityError, match="Invalid determinism value 'tampered'"):
            _retire(writer, candidate)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(receipts.c.retirement_id)) is None
            assert conn.scalar(select(runs.c.payloads_purged_at)) is None


class TestSemantics(SemanticCases):
    """SQLite."""
