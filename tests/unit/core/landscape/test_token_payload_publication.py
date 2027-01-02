"""Source publications bind the exact stored bytes and routed inputs to the fenced write."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, Insert, event, select
from sqlalchemy.engine import ExecutionContext

from elspeth.contracts import Determinism, NodeType, RoutingMode, Row, Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, SchedulerLeaseLostError
from elspeth.contracts.payload_dependencies import PayloadDependencyError
from elspeth.contracts.payload_identity import PayloadUnregisteredError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.scheduler import SourceIngestSpec, TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.core.canonical import stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.payload_fencing import leader_payload_preparation
from elspeth.core.landscape.run_coordination_repository import SeatReleaseOutcome
from elspeth.core.landscape.schema import (
    payload_refusals_table,
    payload_uses_table,
    rows_table,
    run_coordination_events_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import make_factory, recorded_read_ordinal
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload, promoted, staged
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.landscape.test_quarantine_ingest import _Harness, _ingest

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_BLOB = b"child"
_REF = sha256(_BLOB).hexdigest()
_SOURCE = b'{"blob_ref":"' + _REF.encode() + b'"}'
_KEY = sha256(_SOURCE).hexdigest()
_REFUSALS = select(payload_refusals_table)
_READER = '["scalar","read","blob_ref",null]'


def _envelope(ref: str) -> str:
    contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    return sha256(checkpoint_dumps({"data": {"blob_ref": ref}, "contract": contract.to_checkpoint_format()}).encode()).hexdigest()


def _factory(
    db: LandscapeDB,
    tmp_path: Path,
    *,
    determinism: Determinism = Determinism.IO_READ,
    expand_plugin: str = "split",
    policy: RunPayloadPolicy | None = None,
) -> tuple[RecorderFactory, RunPayloadStore, CoordinationToken]:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    graph.add_node("gate", node_type=NodeType.GATE, plugin_name="route")
    graph.add_node("expand", node_type=NodeType.TRANSFORM, plugin_name=expand_plugin)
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
    graph.set_node_step_map({NodeID("source"): 0, NodeID("gate"): 1, NodeID("expand"): 2})
    context = (
        staged(db, tmp_path) if policy is None else RunPayloadContext.stage(db, root=tmp_path / "payload", run_id="a-run", policy=policy)
    )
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


def _web_policy(user_id: str) -> RunPayloadPolicy:
    return replace(RunPayloadPolicy.for_storage(shared=False), read_user_id=user_id, read_auth_provider_type="local")


def _claim(factory: RecorderFactory, leader: CoordinationToken, ref: str) -> tuple[Row, Token, TokenWorkItem]:
    data = {"blob_ref": ref}
    return factory.scheduler.ingest_row_with_initial_claim(
        coordination_token=leader,
        source=SourceIngestSpec("source", recorded_read_ordinal(), 0, 0, 0, "row", "first", data),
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


def _sites(store: RunPayloadStore, table: str, keys: list[str]) -> set[tuple[str, str]]:
    prefixes = {stable_hash((store.run_id, table, key)) for key in keys}
    return {
        (site, digest)
        for ns, _, _, purpose, site, digest in owner_uses(store.db, "RUN", store.run_id)
        if ns == store.binding.namespace and purpose == "CONTENT" and site[:64] in prefixes
    }


def _site(store: RunPayloadStore, table: str, key: str, field: str) -> str:
    return stable_hash((store.run_id, table, key)) + stable_hash(field)


class SourcePublicationCases:
    """The same fenced publication and rejection checks on each database."""

    @pytest.mark.parametrize("scheduled", [False, True])
    @pytest.mark.parametrize("determinism", [Determinism.IO_READ, Determinism.DETERMINISTIC])
    def test_cold_reference_and_source_bytes_are_published_together(
        self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool, determinism: Determinism
    ) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path, determinism=determinism)
        writer = RunPayloadStore.resume(ledger_db, binding=active.binding, token=leader)
        assert writer.store(_BLOB) == _REF
        assert _source(factory, leader, _REF, scheduled=scheduled) == _KEY
        assert active.retrieve(_KEY) == _SOURCE
        assert active.retrieve(_REF) == _BLOB
        assert _sites(active, "rows", ["row"]) == {
            (_site(active, "rows", "row", "source_data_ref"), _KEY),
            (_site(active, "rows", "row", _READER), _REF),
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
            for table in (rows_table, tokens_table, token_work_items_table, payload_uses_table, payload_refusals_table):
                assert conn.execute(select(table)).all() == []

    def test_ingest_failure_rolls_back_publication_and_owner(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)

        def interrupt_claim(
            conn: Connection, cursor: object, statement: str, parameters: object, context: ExecutionContext, executemany: bool
        ) -> None:
            compiled = context.compiled
            if compiled is not None and isinstance(compiled.statement, Insert) and compiled.statement.table is token_work_items_table:
                u = payload_uses_table.c
                assert set(conn.execute(select(u.site, u.digest).where(u.site != ""))) == {
                    (_site(active, "rows", "row", "source_data_ref"), _KEY),
                    (_site(active, "rows", "row", _READER), _REF),
                }
                raise RuntimeError("interrupted after publication")

        event.listen(ledger_db.engine, "before_cursor_execute", interrupt_claim)
        try:
            with pytest.raises(RuntimeError, match="interrupted after publication"):
                _source(factory, leader, _REF, scheduled=True)
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", interrupt_claim)
        with ledger_db.read_only_connection() as conn:
            for table in (rows_table, tokens_table, token_work_items_table):
                assert conn.execute(select(table)).all() == []
            assert conn.execute(select(payload_uses_table).where(payload_uses_table.c.site != "")).all() == []

    def test_source_rejects_prepared_receipt_missing_a_declared_consumer(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        source = SourceIngestSpec("source", recorded_read_ordinal(), 0, 0, 0, "row", "first", {"blob_ref": _REF})
        prepared = factory.data_flow.prepare_source_row(coordination_token=leader, source=source)
        partial = tuple(use for use in prepared.uses if use.digest == _KEY)
        assert len(partial) == 1 and len(prepared.uses) == 2
        with pytest.raises(AuditIntegrityError, match="lacks an accepted site"), ledger_db.write_connection() as conn:
            factory.data_flow.insert_row_with_token_on(conn, coordination_token=leader, prepared=replace(prepared, uses=partial))
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(rows_table)).all() == []

    @pytest.mark.parametrize("scheduled", [False, True])
    @pytest.mark.parametrize(
        "ref,failure", [(_REF, "unregistered_payload"), ("noncanonical-ref-test", "invalid_blob_ref")], ids=["unregistered", "malformed"]
    )
    def test_unusable_reference_is_refused_and_its_row_is_published(
        self, ledger_db: LandscapeDB, tmp_path: Path, scheduled: bool, ref: str, failure: str
    ) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        source = b'{"blob_ref":"' + ref.encode() + b'"}'
        digest = sha256(source).hexdigest()
        assert _source(factory, leader, ref, scheduled=scheduled) == digest
        # The row keeps its original value. Only the association is absent.
        assert active.retrieve(digest) == source
        assert _sites(active, "rows", ["row"]) == {(_site(active, "rows", "row", "source_data_ref"), digest)}
        with ledger_db.read_only_connection() as conn:
            event = conn.execute(_REFUSALS).one()
        assert event.digest == (_REF if ref == _REF else None)
        assert event.worker_id == leader.worker_id
        assert "noncanonical-ref-test" not in event.evidence_json
        evidence = json.loads(event.evidence_json)
        assert evidence["action"] == "payload_reference_refused"
        assert (event.run_id, event.row_id, evidence["owner_table"]) == (leader.run_id, "row", "rows")
        assert evidence["failure"] == failure
        assert evidence["references"] == [{"kind": "scalar", "node_id": "read", "field": "blob_ref", "index": None, "limit": None}]

    def test_web_user_row_reference_scope_matches_an_unknown_reference(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        foreign = active_run_payload(ledger_db, tmp_path / "payload", "owner-run", policy=_web_policy("owner")).store(_BLOB)
        factory, active, leader = _factory(ledger_db, tmp_path, policy=_web_policy("reader"))

        own = active.store(b"current run content")
        journal_content = b"current run journal content"
        journal = sha256(journal_content).hexdigest()
        active.verify((journal,), content={journal: journal_content})
        active.settle_staged()
        unknown = sha256(b"not registered").hexdigest()

        def publish(row_id: str, index: int, ref: str) -> None:
            factory.data_flow.create_row_with_token(
                "source",
                index,
                {"blob_ref": ref},
                row_id=row_id,
                token_id=f"token-{index}",
                source_row_index=index,
                ingest_sequence=index,
                coordination_token=leader,
            )

        with patch.object(files, "read", wraps=files.read) as verifications:
            publish("foreign-row", 0, foreign)
            publish("unknown-row", 1, unknown)
            publish("own-row", 2, own)
            publish("journal-row", 3, journal)
        assert {call.args[1] for call in verifications.call_args_list} == {own, journal}
        assert foreign not in {u[-1] for u in owner_uses(ledger_db, "RUN", leader.run_id)}
        with ledger_db.read_only_connection() as conn:
            refusals = {row.digest: row for row in conn.execute(_REFUSALS)}
        assert set(refusals) == {foreign, unknown}
        evidence = []
        for digest in (foreign, unknown):
            item = json.loads(refusals[digest].evidence_json)
            for field in ("owner_key", "envelope_sha256"):
                item[field] = "<row>"
            evidence.append(item)
        assert evidence[0] == evidence[1]
        assert evidence[0]["failure"] == "unregistered_payload"
        for key, ref in (("own-row", own), ("journal-row", journal)):
            assert (_site(active, "rows", key, _READER), ref) in _sites(active, "rows", [key])
        assert active.store(_BLOB) == foreign
        fresh = RunPayloadStore.resume(ledger_db, binding=active.binding, token=leader, policy=_web_policy("reader"))
        assert fresh.retrieve(foreign) == _BLOB
        assert fresh.verify((foreign,)) == ()
        assert (active.binding.namespace, "RUN", leader.run_id, "SUPPLIED", "", foreign) in owner_uses(ledger_db, "RUN", leader.run_id)

    def test_web_user_row_reference_scope_queries_a_digest_once(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        permitted = active_run_payload(ledger_db, tmp_path / "payload", "owner-run", policy=_web_policy("reader")).store(_BLOB)
        factory, active, leader = _factory(ledger_db, tmp_path, policy=_web_policy("reader"))
        statements: list[str] = []

        def record_statement(_conn, _cursor, statement, _parameters, _context, _many) -> None:
            if "JOIN run_attributions" in statement and "payload_uses" in statement:
                statements.append(statement)

        event.listen(ledger_db.engine, "before_cursor_execute", record_statement)
        try:
            for index in range(5):
                factory.data_flow.create_row_with_token(
                    "source",
                    index,
                    {"blob_ref": permitted},
                    row_id=f"row-{index}",
                    token_id=f"token-{index}",
                    source_row_index=index,
                    ingest_sequence=index,
                    coordination_token=leader,
                )
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", record_statement)

        assert len(statements) == 1
        assert " IN (" in statements[0]
        for i in range(5):
            key = f"row-{i}"
            assert (_site(active, "rows", key, _READER), permitted) in _sites(active, "rows", [key])
        assert (active.binding.namespace, "RUN", leader.run_id, "SUPPLIED", "", permitted) not in owner_uses(
            ledger_db, "RUN", leader.run_id
        )

    @pytest.mark.parametrize("retry_id", [None])
    def test_interrupted_source_preparation_preserves_the_original_refusal(
        self, ledger_db: LandscapeDB, tmp_path: Path, retry_id: str | None
    ) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        row_id = stable_hash((leader.run_id, "source", 0))[:32]
        source = SourceIngestSpec("source", recorded_read_ordinal(), 0, 0, 0, row_id, "uncommitted", {"blob_ref": _REF})
        factory.data_flow.prepare_source_row(coordination_token=leader, source=source)
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(rows_table)).all() == []
            saved = conn.execute(_REFUSALS).one()
            assert (saved.row_id, saved.digest) == (row_id, _REF)
        assert active.store(_BLOB) == _REF
        fresh = RunPayloadStore.resume(ledger_db, binding=active.binding, token=leader, dependencies=active.dependencies)
        flow = make_factory(ledger_db, payload_store=fresh).data_flow
        with pytest.raises(AuditIntegrityError, match="different envelope"):
            flow.create_row_with_token(
                "source", 0, {"blob_ref": _REF, "extra": 1}, source_row_index=0, ingest_sequence=0, coordination_token=leader
            )
        row, _ = flow.create_row_with_token(
            "source", 0, source.data, source_row_index=0, ingest_sequence=0, row_id=retry_id, coordination_token=leader
        )
        if retry_id is None:
            assert row.row_id == row_id
        assert _sites(fresh, "rows", [row.row_id]) == {(_site(fresh, "rows", row.row_id, "source_data_ref"), _KEY)}
        with pytest.raises(PayloadNotFoundError):
            fresh.read_registered(_REF, declared=True, row_ids=(row.row_id,), step="read")
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(_REFUSALS.where(payload_refusals_table.c.row_id == row_id)).one() == saved

    def test_refusal_is_fixed_for_the_row_but_not_for_another(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        _source(factory, leader, _REF, scheduled=False)
        assert active.store(_BLOB) == _REF
        contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
        children, _ = factory.data_flow.expand_token(
            TokenRef(token_id="first", run_id=leader.run_id),
            "row",
            [{"blob_ref": _REF}],
            member_token=leader.membership,
            node_id="expand",
            output_contract=contract,
            step_in_pipeline=2,
        )
        (child,) = children
        assert _sites(active, "tokens", [child.token_id]) == {(_site(active, "tokens", child.token_id, "token_data_ref"), _envelope(_REF))}
        factory.data_flow.create_row_with_token(
            "source",
            1,
            {"blob_ref": _REF},
            row_id="next",
            token_id="next",
            source_row_index=1,
            ingest_sequence=1,
            coordination_token=leader,
        )
        assert (_site(active, "rows", "next", _READER), _REF) in _sites(active, "rows", ["next"])
        with ledger_db.read_only_connection() as conn:
            assert len(conn.execute(_REFUSALS).all()) == 1

    def test_expansion_publishes_each_output_with_only_its_usable_references(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        _source(factory, leader, _REF, scheduled=False)
        absent = sha256(b"never registered").hexdigest()
        children, _ = factory.data_flow.expand_token(
            TokenRef(token_id="first", run_id=leader.run_id),
            "row",
            [{"blob_ref": _REF}, {"blob_ref": "wrong-format"}, {"blob_ref": absent}],
            member_token=leader.membership,
            node_id="expand",
            output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
            step_in_pipeline=2,
        )
        assert len(children) == 3
        assert _sites(active, "tokens", [c.token_id for c in children]) == {
            (_site(active, "tokens", child.token_id, "token_data_ref"), _envelope(ref))
            for child, ref in zip(children, (_REF, "wrong-format", absent), strict=True)
        } | {(_site(active, "tokens", children[0].token_id, _READER), _REF)}
        with ledger_db.read_only_connection() as conn:
            evidence = [json.loads(item.evidence_json) for item in conn.execute(_REFUSALS)]
        assert sorted(item["failure"] for item in evidence) == ["invalid_blob_ref", "unregistered_payload"]
        assert "wrong-format" not in str(evidence)

    @pytest.mark.parametrize(
        "ref,error",
        [("wrong-format", PayloadDependencyError), (_REF, PayloadUnregisteredError)],
        ids=["malformed", "unregistered"],
    )
    def test_reference_that_a_producer_wrote_is_never_a_row_refusal(
        self, ledger_db: LandscapeDB, tmp_path: Path, ref: str, error: type[Exception]
    ) -> None:
        """A fetch step stored these bytes itself, so a bad reference in its output is damaged evidence."""
        factory, _, leader = _factory(ledger_db, tmp_path, expand_plugin="blob_fetch")
        _source(factory, leader, "n/a", scheduled=False)
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(_REFUSALS).all()
        with pytest.raises(error):
            factory.data_flow.expand_token(
                TokenRef(token_id="first", run_id=leader.run_id),
                "row",
                [{"blob_ref": ref}],
                member_token=leader.membership,
                node_id="expand",
                output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
                step_in_pipeline=2,
            )
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(_REFUSALS).all() == before
            assert conn.execute(select(tokens_table.c.token_id)).scalar_one() == "first"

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
        assert _sites(active, "rows", [row.row_id]) == {(_site(active, "rows", row.row_id, "source_data_ref"), row.source_data_ref)}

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
        assert len(children) == 2
        assert _sites(active, "tokens", [c.token_id for c in children]) == {(_site(active, "tokens", children[0].token_id, _READER), _REF)}

    def test_fork_refusal_requires_the_current_item_and_keeps_both_children(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, active, leader = _factory(ledger_db, tmp_path)
        active.store(_BLOB)
        row, token, item = _claim(factory, leader, _REF)
        refused = PipelineRow({"blob_ref": "not-a-reference"}, SchemaContract(mode="OBSERVED", fields=(), locked=True))

        def fork(work_item: TokenWorkItem) -> list[Token]:
            children, _ = factory.data_flow.fork_token(
                TokenRef(token_id=token.token_id, run_id=leader.run_id),
                row.row_id,
                ["right", "left"],
                member_token=leader.membership,
                work_item=work_item,
                node_id="gate",
                row_data=refused,
                step_in_pipeline=1,
            )
            return children

        with pytest.raises(SchedulerLeaseLostError):
            fork(replace(item, attempt=item.attempt + 1))
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(_REFUSALS).all() == []
        first = fork(item)
        assert len(first) == 2
        assert [child.token_id for child in fork(item)] == [child.token_id for child in first]
        assert _sites(active, "tokens", [c.token_id for c in first]) == set()
        with ledger_db.read_only_connection() as conn:
            decision = conn.execute(_REFUSALS).one()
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
        assert child.token_data_ref == _envelope(other)
        assert ref == _envelope(_REF)
        assert _sites(active, "tokens", [child.token_id, merged.token_id]) == {
            (_site(active, "tokens", key, role), digest)
            for key, blob in ((child.token_id, other), (merged.token_id, _REF))
            for role, digest in (("token_data_ref", _envelope(blob)), (_READER, blob))
        }

    def test_exchanged_children_stop_cold_recovery(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        factory, store, leader = _factory(ledger_db, tmp_path)
        left, right = store.store(_BLOB), store.store(b"other")
        row, parent, item = _claim(factory, leader, left)
        ref = TokenRef(token_id=parent.token_id, run_id=leader.run_id)
        children, _ = factory.data_flow.expand_token(
            ref,
            row.row_id,
            [{"blob_ref": left}, {"blob_ref": right}],
            member_token=leader.membership,
            work_item=item,
            node_id="expand",
            output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
            step_in_pipeline=2,
        )
        with ledger_db.write_connection() as conn:
            for child, blob in zip(children, (right, left), strict=True):
                assert (
                    conn.execute(
                        tokens_table.update().where(tokens_table.c.token_id == child.token_id).values(token_data_ref=_envelope(blob))
                    ).rowcount
                    == 1
                )
        fresh = RunPayloadStore.resume(ledger_db, binding=store.binding, token=leader, dependencies=store.dependencies)
        with patch.object(files, "read", wraps=files.read) as reads, pytest.raises(AuditIntegrityError, match="site"):
            make_factory(ledger_db, payload_store=fresh).data_flow.read_committed_expansion(
                ref, member_token=leader.membership, work_item=item
            )
        reads.assert_not_called()

    def test_repeated_expansion_never_replaces_a_lost_decision(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """The first commit decided this reference. Its missing record is damage, even if the same decision fits."""
        factory, _, leader = _factory(ledger_db, tmp_path)
        _source(factory, leader, "n/a", scheduled=False)

        def expand() -> list[str]:
            children, _ = factory.data_flow.expand_token(
                TokenRef(token_id="first", run_id=leader.run_id),
                "row",
                [{"blob_ref": _REF}],
                member_token=leader.membership,
                node_id="expand",
                output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
                step_in_pipeline=2,
            )
            return [child.token_id for child in children]

        assert expand() == expand()
        events = payload_refusals_table
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql(
                "DROP TRIGGER trg_payload_refusals_delete" + (" ON payload_refusals" if conn.dialect.name == "postgresql" else "")
            )
            assert conn.execute(events.delete().where(events.c.digest == _REF)).rowcount == 1
        active_run_payload(ledger_db, tmp_path / "payload", "other").store(_BLOB)
        with pytest.raises(AuditIntegrityError, match="site"):
            expand()
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(_REFUSALS.where(events.c.digest == _REF)).all() == []


class TestSQLiteSourcePublications(SourcePublicationCases):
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
