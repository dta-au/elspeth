"""Source publications bind the exact stored bytes and routed inputs to the fenced write."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, event, select
from sqlalchemy.engine import ExecutionContext

from elspeth.contracts import Determinism, NodeType, RoutingMode, Row, Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, SchedulerLeaseLostError
from elspeth.contracts.payload_dependencies import PayloadDependencyError
from elspeth.contracts.payload_identity import PayloadAttemptError
from elspeth.contracts.scheduler import SourceIngestSpec, TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.payload_fencing import leader_payload_preparation
from elspeth.core.landscape.run_coordination_repository import SeatReleaseOutcome
from elspeth.core.landscape.schema import (
    PayloadAuditEventKind,
    payload_acquisitions_table,
    payload_associations_table,
    payload_attempts_table,
    payload_audit_events_table,
    payload_claims_table,
    payload_declarations_table,
    payload_publications_table,
    rows_table,
    run_coordination_events_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.unit.core.landscape.test_quarantine_ingest import _Harness, _ingest
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_BLOB = b"child"
_REF = sha256(_BLOB).hexdigest()
_SOURCE = b'{"blob_ref":"' + _REF.encode() + b'"}'
_KEY = sha256(_SOURCE).hexdigest()


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as ledger:
        yield ledger


def _factory(
    db: LandscapeDB, tmp_path: Path, *, determinism: Determinism = Determinism.IO_READ
) -> tuple[RecorderFactory, RunPayloadStore, CoordinationToken]:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("gate", node_type=NodeType.GATE, plugin_name="route")
    graph.add_node("expand", node_type=NodeType.TRANSFORM, plugin_name="split")
    graph.add_node("collect", node_type=NodeType.COLLECTOR, plugin_name="collect")
    graph.add_node("coalesce", node_type=NodeType.COALESCE, plugin_name="coalesce")
    graph.add_node("read", node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": "blob_ref"})
    graph.add_node("sink_bad", node_type=NodeType.SINK, plugin_name="json")
    graph.add_edge("source", "gate", label="continue")
    graph.add_edge("gate", "expand", label="left", mode=RoutingMode.COPY)
    graph.add_edge("gate", "sink_bad", label="right", mode=RoutingMode.COPY)
    graph.add_edge("expand", "collect", label="continue")
    graph.add_edge("collect", "read", label="continue")
    graph.add_edge("coalesce", "read", label="continue")
    graph.add_edge("source", "sink_bad", label="__quarantine__", mode=RoutingMode.DIVERT)
    context = staged(db, tmp_path)
    leader = promoted(context)
    active = context.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
    factory = make_factory(db, payload_store=active)
    for node_id, kind in (
        ("source", NodeType.SOURCE),
        ("gate", NodeType.GATE),
        ("expand", NodeType.TRANSFORM),
        ("collect", NodeType.COLLECTOR),
        ("coalesce", NodeType.COALESCE),
        ("read", NodeType.TRANSFORM),
        ("sink_bad", NodeType.SINK),
    ):
        factory.data_flow.register_node(
            node_id,
            kind,
            "1.0",
            {},
            node_id=node_id,
            determinism=determinism if kind is NodeType.SOURCE else Determinism.DETERMINISTIC,
            schema_config=_SCHEMA,
            coordination_token=leader,
        )
    return factory, active, leader


def _claim(factory: RecorderFactory, leader: CoordinationToken, ref: str) -> tuple[Row, Token, TokenWorkItem]:
    data = {"blob_ref": ref}
    return factory.scheduler.ingest_row_with_initial_claim(
        coordination_token=leader,
        source=SourceIngestSpec("source", 0, 0, 0, "row", "first", data),
        data_flow=factory.data_flow,
        execution=factory.execution,
        node_id="gate",
        step_index=1,
        row_payload_json=factory.scheduler.serialize_row_payload(
            PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))
        ),
        lease_owner=leader.worker_id,
        lease_seconds=60,
    )


def _source(factory: RecorderFactory, leader: CoordinationToken, ref: str, *, scheduled: bool) -> str | None:
    if scheduled:
        row, _, _ = _claim(factory, leader, ref)
    else:
        row, _ = factory.data_flow.create_row_with_token(
            "source", 0, {"blob_ref": ref}, row_id="row", token_id="first", source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
    return row.source_data_ref


def _roles(db: LandscapeDB, *, owner_table: str = "rows") -> set[tuple[str, str, str, bool, int]]:
    p, f, d = payload_publications_table, payload_associations_table, payload_declarations_table
    with db.read_only_connection() as conn:
        records = conn.execute(
            select(p.c.owner_key, f.c.field_name, f.c.sha256, f.c.critical, d.c.edge_count)
            .join_from(p, f, p.c.publication_id == f.c.publication_id)
            .join_from(p, d, p.c.publication_id == d.c.publication_id)
            .where(p.c.owner_table == owner_table)
        )
        return {tuple(row) for row in records}


class SourcePublicationCases:
    """The same fenced publication and rejection checks on each database."""

    @pytest.mark.parametrize("scheduled", [False, True])
    @pytest.mark.parametrize("determinism,critical", [(Determinism.IO_READ, True), (Determinism.DETERMINISTIC, False)])
    def test_cold_reference_and_source_bytes_are_published_together(
        self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool, determinism: Determinism, critical: bool
    ) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path, determinism=determinism)
        writer = RunPayloadStore.resume(ledger_db, binding=active.binding, token=leader)
        assert writer.store(_BLOB) == _REF
        assert _source(factory, leader, _REF, scheduled=scheduled) == _KEY
        assert active.retrieve(_KEY) == _SOURCE
        assert active.retrieve(_REF) == _BLOB
        assert _roles(ledger_db) == {
            ("row", "source_data_ref", _KEY, critical, 0),
            ("row", '["scalar","read","blob_ref",null]', _REF, True, 0),
        }

    @pytest.mark.parametrize(
        "scheduled,ref,verb",
        [(False, _REF, "create_row_with_token"), (True, "noncanonical-ref-test", "ingest_row_with_initial_claim")],
    )
    def test_released_leader_records_only_the_refused_outer_operation(
        self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool, ref: str, verb: str
    ) -> None:
        factory, _, leader = _factory(ledger_db, tmp_path)
        assert factory.run_coordination.release_seat(token=leader) is SeatReleaseOutcome.RELEASED
        with pytest.raises(RunLeadershipLostError) as refused:
            _source(factory, leader, ref, scheduled=scheduled)
        assert refused.value.verb == verb
        events = run_coordination_events_table.c
        with ledger_db.read_only_connection() as conn:
            refusal = conn.execute(select(run_coordination_events_table).where(events.event_type == "fence_refusal")).one()
            assert (refusal.run_id, refusal.worker_id, refusal.leader_epoch) == (leader.run_id, leader.worker_id, leader.leader_epoch)
            assert json.loads(refusal.context_json) == {"verb": verb}
            for table in (rows_table, tokens_table, token_work_items_table, payload_attempts_table, payload_audit_events_table):
                assert conn.execute(select(table)).all() == []

    def test_ingest_failure_rolls_back_publication_and_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)

        def interrupt_claim(
            conn: Connection, cursor: object, statement: str, parameters: object, context: ExecutionContext, executemany: bool
        ) -> None:
            compiled = context.compiled
            if compiled is not None and isinstance(compiled.statement, Insert) and compiled.statement.table is token_work_items_table:
                published = payload_publications_table.c
                assert conn.scalar(select(published.owner_key).where(published.owner_table == "rows")) == "row"
                raise RuntimeError("interrupted after publication")

        event.listen(ledger_db.engine, "before_cursor_execute", interrupt_claim)
        try:
            with pytest.raises(RuntimeError, match="interrupted after publication"):
                _source(factory, leader, _REF, scheduled=True)
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", interrupt_claim)
        with ledger_db.read_only_connection() as conn:
            for table in (rows_table, tokens_table, token_work_items_table, payload_associations_table):
                assert conn.execute(select(table)).all() == []
            assert conn.execute(select(payload_publications_table).where(payload_publications_table.c.owner_table != "runs")).all() == []

    def test_source_rejects_prepared_receipt_missing_a_declared_consumer(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        source = SourceIngestSpec("source", 0, 0, 0, "row", "first", {"blob_ref": _REF})
        prepared = factory.data_flow.prepare_source_row(coordination_token=leader, source=source)
        assert prepared.publication is not None
        receipt = prepared.publication.receipt
        partial = active.prepare(
            tuple(a for a in receipt.associations if a.field_name == "source_data_ref"),
            publication_id=receipt.publication_id,
            operation_id=receipt.operation_id,
            owner_table=receipt.owner_table,
            owner_key=receipt.owner_key,
        )
        with pytest.raises(AuditIntegrityError, match="does not match the row"), ledger_db.write_connection() as conn:
            factory.data_flow.insert_row_with_token_on(conn, coordination_token=leader, prepared=replace(prepared, publication=partial))
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(rows_table)).all() == []

    @pytest.mark.parametrize("scheduled", [False, True])
    def test_unregistered_dependency_requires_staging_before_ingest(self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        with pytest.raises(PayloadAttemptError, match=r"no registered payload.*stage") as refusal:
            _source(factory, leader, _REF, scheduled=scheduled)
        assert _REF not in str(refusal.value)
        with ledger_db.read_only_connection() as conn:
            for table in (rows_table, tokens_table, token_work_items_table):
                assert conn.execute(select(table)).all() == []
        assert active.store(_BLOB) == _REF
        assert _source(factory, leader, _REF, scheduled=scheduled) == _KEY

    @pytest.mark.parametrize("scheduled", [False, True])
    def test_invalid_dependency_refuses_runnable_ingest_without_exposing_row(
        self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool
    ) -> None:
        factory, _, leader = _factory(ledger_db, tmp_path)
        for _ in range(2):
            with pytest.raises(PayloadDependencyError) as rejected:
                _source(factory, leader, "noncanonical-ref-test", scheduled=scheduled)
            assert rejected.value.manifest.rejections[0].field == "blob_ref"
        with ledger_db.read_only_connection() as conn:
            for table in (
                rows_table,
                tokens_table,
                token_work_items_table,
                payload_attempts_table,
                payload_acquisitions_table,
                payload_claims_table,
            ):
                assert conn.execute(select(table)).all() == []
            assert conn.execute(select(payload_publications_table).where(payload_publications_table.c.owner_table != "runs")).all() == []
            event = conn.execute(select(payload_audit_events_table)).one()
        assert event.event_kind == PayloadAuditEventKind.DECISION
        assert event.sha256 == sha256(b'{"blob_ref":"noncanonical-ref-test"}').hexdigest()
        assert event.actor_id == leader.worker_id
        assert "noncanonical-ref-test" not in event.evidence_json
        evidence = json.loads(event.evidence_json)
        assert evidence["action"] == "payload_dependency_rejected"
        assert evidence["owner_table"] == "rows"
        assert evidence["run_id"] == leader.run_id
        assert evidence["rejections"] == [
            {"kind": "scalar", "node_id": "read", "field": "blob_ref", "failure": "invalid_blob_ref", "index": None, "limit": None}
        ]

    def test_member_rejects_entire_expansion_before_storing_any_output(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        _source(factory, leader, _REF, scheduled=False)
        protected = (tokens_table, payload_attempts_table, payload_acquisitions_table, payload_claims_table, payload_publications_table)
        with ledger_db.read_only_connection() as conn:
            before = [conn.execute(select(table).order_by(*table.primary_key.columns)).all() for table in protected]
        for _ in range(2):
            with pytest.raises(PayloadDependencyError):
                factory.data_flow.expand_token(
                    TokenRef(token_id="first", run_id=leader.run_id),
                    "row",
                    [{"blob_ref": _REF}, {"blob_ref": "wrong-format"}],
                    member_token=leader.membership,
                    node_id="expand",
                    output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
                    step_in_pipeline=2,
                )
        with ledger_db.read_only_connection() as conn:
            assert [conn.execute(select(table).order_by(*table.primary_key.columns)).all() for table in protected] == before
            event = conn.execute(
                select(payload_audit_events_table).where(payload_audit_events_table.c.operation_id.startswith("reject:"))
            ).one()
        assert "wrong-format" not in event.evidence_json
        assert json.loads(event.evidence_json)["owner_table"] == "tokens"

    def test_runnable_source_cannot_be_recorded_using_a_payload_free_repository(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, _, leader = _factory(ledger_db, tmp_path)
        with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
            _source(RecorderFactory(ledger_db), leader, _REF, scheduled=False)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(rows_table)).all() == []

    def test_source_quarantine_preserves_rejected_bytes_without_running_readers(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        edge = factory.data_flow.register_edge("source", "sink_bad", "__quarantine__", RoutingMode.DIVERT, coordination_token=leader)
        result = _ingest(_Harness(ledger_db, factory, leader, edge.edge_id), {"blob_ref": "invalid"})
        with ledger_db.read_only_connection() as conn:
            row = conn.execute(select(rows_table)).one()
            assert conn.scalar(select(token_work_items_table.c.row_id)) == row.row_id == result.token.row_id
        assert active.retrieve(row.source_data_ref) == b'{"blob_ref":"invalid"}'
        assert _roles(ledger_db) == {(row.row_id, "source_data_ref", row.source_data_ref, True, 0)}

    def test_fork_publishes_only_the_chosen_branch_inputs_including_an_empty_branch(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        data = {"blob_ref": _REF}
        payload = PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))
        row, token, item = _claim(factory, leader, _REF)
        children, _ = factory.data_flow.fork_token(
            TokenRef(token_id=token.token_id, run_id=leader.run_id),
            row.row_id,
            ["left", "right"],
            member_token=WorkerMembershipToken(run_id=leader.run_id, worker_id=leader.worker_id),
            work_item=item,
            node_id="gate",
            row_data=payload,
            step_in_pipeline=1,
        )
        assert _roles(ledger_db, owner_table="tokens") == {(children[0].token_id, '["scalar","read","blob_ref",null]', _REF, True, 0)}
        pubs, decl = payload_publications_table, payload_declarations_table
        with ledger_db.read_only_connection() as conn:
            declared = conn.execute(
                select(pubs.c.owner_key, decl.c.edge_count)
                .join_from(pubs, decl, pubs.c.publication_id == decl.c.publication_id)
                .where(pubs.c.owner_table == "tokens")
            ).all()
        assert sorted(declared) == sorted((child.token_id, 0) for child in children)

    def test_fork_refusal_requires_the_current_item_and_records_no_children(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        row, token, item = _claim(factory, leader, _REF)
        refused = PipelineRow({"blob_ref": "not-a-reference"}, SchemaContract(mode="OBSERVED", fields=(), locked=True))

        def reject(work_item: TokenWorkItem) -> None:
            factory.data_flow.fork_token(
                TokenRef(token_id=token.token_id, run_id=leader.run_id),
                row.row_id,
                ["right", "left"],
                member_token=leader.membership,
                work_item=work_item,
                node_id="gate",
                row_data=refused,
                step_in_pipeline=1,
            )

        decisions = select(payload_audit_events_table).where(payload_audit_events_table.c.operation_id.startswith("reject:"))
        with pytest.raises(SchedulerLeaseLostError):
            reject(replace(item, attempt=item.attempt + 1))
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(decisions).all() == []
        for _ in range(2):
            with pytest.raises(PayloadDependencyError):
                reject(item)
        with ledger_db.read_only_connection() as conn:
            decision = conn.execute(decisions).one()
            assert conn.execute(select(tokens_table.c.token_id)).scalar_one() == token.token_id
        assert "not-a-reference" not in decision.evidence_json
        assert json.loads(decision.evidence_json)["owner_table"] == "tokens"

    def test_expand_and_collect_publish_their_own_envelopes_and_cold_dependencies(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path, determinism=Determinism.DETERMINISTIC)
        active.store(_BLOB)
        _source(factory, leader, _REF, scheduled=False)
        other = RunPayloadStore.resume(ledger_db, binding=active.binding, token=leader).store(b"updated")
        contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
        children, group_id = factory.data_flow.expand_token(
            TokenRef(token_id="first", run_id=leader.run_id),
            "row",
            [{"blob_ref": other}],
            member_token=WorkerMembershipToken(run_id=leader.run_id, worker_id=leader.worker_id),
            node_id="expand",
            output_contract=contract,
            step_in_pipeline=2,
        )
        (child,) = children
        result = factory.data_flow.collect_tokens(
            [TokenRef(token_id=child.token_id, run_id=leader.run_id)],
            group_id,
            "collect",
            [{"blob_ref": _REF}],
            [contract],
            coordination_token=leader,
            step_in_pipeline=3,
        )
        (merged,) = result.children
        with ledger_db.read_only_connection() as conn:
            ref = conn.scalar(select(tokens_table.c.token_data_ref).where(tokens_table.c.token_id == merged.token_id))
        assert child.token_data_ref is not None
        assert ref is not None
        assert _roles(ledger_db, owner_table="tokens") == {
            (child.token_id, "token_data_ref", child.token_data_ref, False, 0),
            (child.token_id, '["scalar","read","blob_ref",null]', other, True, 0),
            (merged.token_id, "token_data_ref", ref, False, 0),
            (merged.token_id, '["scalar","read","blob_ref",null]', _REF, True, 0),
        }


class TestSQLiteSourcePublications(SourcePublicationCases):
    """Use a disposable local database backed by a real payload directory."""

    def test_unrelated_leadership_loss_is_never_reattributed(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, _, leader = _factory(ledger_db, tmp_path)
        for other, verb in (
            (replace(leader, run_id="other"), "payload_acquisition"),
            (replace(leader, worker_id="other"), "payload_acquisition"),
            (replace(leader, leader_epoch=leader.leader_epoch + 1), "payload_acquisition"),
            (leader, "create_row_with_token"),
        ):
            loss = RunLeadershipLostError(run_id=other.run_id, worker_id=other.worker_id, leader_epoch=other.leader_epoch, verb=verb)
            with (
                pytest.raises(RunLeadershipLostError) as raised,
                leader_payload_preparation(ledger_db.engine, coordination_token=leader, verb="ingest_row_with_initial_claim"),
            ):
                raise loss
            assert raised.value is loss
        with ledger_db.read_only_connection() as conn:
            events = run_coordination_events_table.c
            assert conn.execute(select(events.event_id).where(events.event_type == "fence_refusal")).all() == []
