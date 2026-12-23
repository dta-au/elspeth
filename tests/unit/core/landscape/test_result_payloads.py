"""Sink and aggregation result claims through real RUNNABLE writers and registered storage."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, event, func, select

from elspeth.contracts import (
    AggregationResultMember,
    AggregationResultReceipt,
    BatchStatus,
    CallType,
    Determinism,
    NodeStateStatus,
    NodeType,
    OutputMode,
    TriggerType,
)
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import AggregationMemberAction
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.node_state_context import AggregationFlushContext
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthorityError,
    PayloadPublicationError,
    PayloadUnregisteredError,
)
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    SinkEffectAttemptAction,
    SinkEffectAttemptRequest,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionMode,
    SinkEffectMember,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectState,
)
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.data_flow.outcomes import record_buffered_outcome_guarded
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution import result_payloads
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.execution.result_payloads import SinkPayloads
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.execution.sink_effect_reservation import SinkEffectReservation
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    aggregation_result_outputs_table,
    aggregation_results_table,
    coalesce_effects_table,
    payload_acquisitions_table,
    payload_associations_table,
    payload_audit_events_table,
    payload_declarations_table,
    payload_obligations_table,
    payload_publications_table,
    run_coordination_table,
    sink_effect_attempts_table,
    sink_effect_members_table,
    sink_effects_table,
    tokens_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore, publish_page_on, require_prior_page_on
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import make_factory, record_statement_binds
from tests.unit.core.landscape.test_sink_effect_finalization import _descriptor, _request
from tests.unit.core.landscape.test_sink_effect_lifecycle import _returned_member_attempt
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.core.landscape.test_token_payload_controls import _Path, _prepare
from tests.unit.core.payload_ledger.test_runtime import promoted, staged
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request

_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_BATCH = "batch-1"


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@dataclass(frozen=True)
class _Writer:
    db: LandscapeDB
    factory: RecorderFactory
    store: RunPayloadStore
    leader: CoordinationToken

    def resume(self) -> RecorderFactory:
        fresh = RunPayloadStore.resume(self.db, binding=self.store.binding, token=self.leader, dependencies=self.store.dependencies)
        return make_factory(self.db, payload_store=fresh)

    def sink_members(self, *, count: int = 2, same_payload: bool = False) -> tuple[SinkEffectMember, ...]:
        candidates = []
        for i in range(count):
            data = {"ordinal": 0 if same_payload else i}
            if i >= 2:
                self.factory.data_flow.create_row_with_token(
                    "source",
                    i,
                    {"source": i},
                    row_id=f"row-{i}",
                    token_id=f"tok-{i}",
                    source_row_index=i,
                    ingest_sequence=i,
                    coordination_token=self.leader,
                )
            self.factory.execution.begin_node_state(
                f"tok-{i}",
                "sink",
                3,
                data,
                state_id=f"sink-{i}",
                member_token=self.leader.membership,
            )
            candidates.append(SinkEffectMemberCandidate(token_id=f"tok-{i}", row=data))
        return resolve_sink_effect_members(self.factory, candidates)

    def start_batch(self) -> None:
        execution = self.factory.execution
        execution.begin_node_state("tok-0", "aggregate", 1, {"value": 1}, state_id="flush", member_token=self.leader.membership)
        execution.create_batch("aggregate", batch_id=_BATCH, coordination_token=self.leader)
        with fenced_leader_transaction(self.db.engine, token=self.leader, window_seconds=300, verb="test_result_membership") as conn:
            for i in range(2):
                add_batch_member_guarded(conn, batch_id=_BATCH, token_id=f"tok-{i}", ordinal=i, expected_run_id=self.leader.run_id)
                record_buffered_outcome_guarded(
                    conn, run_id=self.leader.run_id, token_id=f"tok-{i}", batch_id=_BATCH, recorded_at=datetime.now(UTC)
                )
        execution.update_batch_status(_BATCH, BatchStatus.EXECUTING, state_id="flush", coordination_token=self.leader)

    def complete(self, factory: RecorderFactory, ref: str) -> AggregationResultReceipt:
        rows = tuple(PipelineRow({"blob_ref": ref, "ordinal": i}, _CONTRACT) for i in range(2))
        return factory.execution.complete_aggregation_result(
            batch_id=_BATCH,
            aggregation_node_id="aggregate",
            state_id="flush",
            coordination_token=self.leader,
            trigger_type=TriggerType.END_OF_SOURCE,
            output_mode=OutputMode.TRANSFORM,
            output_rows=rows,
            output_shape="multi",
            output_hash=stable_hash([row.to_dict() for row in rows]),
            members=tuple(
                AggregationResultMember(
                    member_ref=TokenRef(token_id=f"tok-{i}", run_id=self.leader.run_id),
                    action=AggregationMemberAction.CONSUME_BATCH,
                    error_hash=None,
                )
                for i in range(2)
            ),
            expansion_parent_token_id="tok-0",
            duration_ms=1.0,
            success_reason_json=None,
            context_after=AggregationFlushContext(
                trigger_type=TriggerType.END_OF_SOURCE.value,
                buffer_size=2,
                batch_id=_BATCH,
                flush_index=1,
                rows_seen_total=2,
                row_start=1,
                row_end=2,
                is_end_of_source=True,
            ),
        )


def _roles(db: LandscapeDB, owner: str) -> set[tuple[str, str, str, bool, int]]:
    p, a, d = payload_publications_table, payload_associations_table, payload_declarations_table
    with db.read_only_connection() as conn:
        result = conn.execute(
            select(p.c.owner_key, a.c.field_name, a.c.sha256, a.c.critical, d.c.edge_count)
            .join_from(p, a, p.c.publication_id == a.c.publication_id)
            .join_from(p, d, p.c.publication_id == d.c.publication_id)
            .where(p.c.owner_table == owner)
        )
        return {tuple(row) for row in result}


def _supplied(db: LandscapeDB) -> set[str]:
    a = payload_acquisitions_table.c
    with db.read_only_connection() as conn:
        return set(conn.scalars(select(a.attempt_id).where(a.supplied.is_(True))))


def _omit(db: LandscapeDB, table: str, key: str) -> None:
    p, d = payload_publications_table, payload_declarations_table
    with db.write_connection() as conn:
        identity = conn.execute(select(p.c.publication_id).where(p.c.owner_table == table, p.c.owner_key == key)).scalar_one()
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql("DROP TRIGGER trg_payload_declarations_delete ON payload_declarations")
        else:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_declarations_delete")
        assert conn.execute(d.delete().where(d.c.publication_id == identity)).rowcount == 1


@contextmanager
def _unreferenced(db: LandscapeDB) -> Iterator[Connection]:
    """A connection on which one record can be damaged and put back while others refer to it."""
    with db.engine.connect() as conn:
        sqlite = conn.dialect.name == "sqlite"
        # SQLite reads this pragma only outside a transaction: give it to the driver.
        driver: Any = conn.connection.driver_connection
        if sqlite:
            driver.execute("PRAGMA foreign_keys = OFF")
        else:
            conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        yield conn
        conn.commit()
        if sqlite:
            driver.execute("PRAGMA foreign_keys = ON")


def _nothing_reserved(db: LandscapeDB) -> None:
    with db.read_only_connection() as conn:
        for table in (sink_effects_table, sink_effect_members_table):
            assert conn.scalar(select(func.count()).select_from(table)) == 0
    assert _roles(db, "sink_effect_members") == set()


class ResultPayloadCases:
    @pytest.fixture
    def writer(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Writer:
        graph = ExecutionGraph()
        nodes = (
            ("source", NodeType.SOURCE, "csv"),
            ("aggregate", NodeType.AGGREGATION, "count_agg"),
            ("reader", NodeType.TRANSFORM, "blob_text_expand"),
            ("sink", NodeType.SINK, "json"),
        )
        for name, kind, plugin in nodes:
            graph.add_node(name, node_type=kind, plugin_name=plugin, config={"blob_ref_field": "blob_ref"} if name == "reader" else {})
        for source, target in (("source", "aggregate"), ("aggregate", "reader"), ("reader", "sink")):
            graph.add_edge(source, target, label="continue")
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        store = context.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
        factory = make_factory(ledger_db, payload_store=store)
        for name, kind, plugin in nodes:
            factory.data_flow.register_node(
                plugin,
                kind,
                "1.0",
                {},
                node_id=name,
                determinism=Determinism.DETERMINISTIC,
                schema_config=_SCHEMA,
                coordination_token=leader,
            )
        ref = store.store(b"source")
        for i in range(2):
            factory.data_flow.create_row_with_token(
                "source",
                i,
                {"blob_ref": ref, "source": i},
                row_id=f"row-{i}",
                token_id=f"tok-{i}",
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader,
            )
        return _Writer(ledger_db, factory, store, leader)

    def test_sink_rebatch_binds_actual_dense_member_ids_and_reuses_published_bytes(self, writer: _Writer) -> None:
        members = writer.sink_members()
        run = writer.leader.run_id
        effects = writer.factory.execution.sink_effects
        first = effects.reserve(_pipeline_request(run, "sink", members[:1]), coordination_token=writer.leader)
        assert first.new_effect is not None
        before = _supplied(writer.db)
        request = _pipeline_request(run, "sink", members)
        second = effects.reserve(request, coordination_token=writer.leader)
        assert second.open_effect_ids == (first.new_effect.effect_id,)
        assert second.new_effect is not None
        durable = (*effects.get_members(first.new_effect.effect_id), *effects.get_members(second.new_effect.effect_id))
        assert [r.ordinal for r in durable] == [0, 0]
        assert _roles(writer.db, "sink_effect_members") == {
            (canonical_json((r.effect_id, r.ordinal)), "payload_hash", r.payload_hash, False, 0) for r in durable
        }
        current = _supplied(writer.db)
        assert len(current - before) == 1
        replay = writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
        assert replay.new_effect is None
        assert set(replay.open_effect_ids) == {r.effect_id for r in durable}
        assert _supplied(writer.db) == current
        _omit(writer.db, "sink_effect_members", canonical_json((durable[-1].effect_id, 0)))
        with pytest.raises(PayloadPublicationDiscrepancy):
            writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)

    @pytest.mark.parametrize("split", [False, True], ids=["one-page", "repeated-payload-across-pages"])
    def test_sink_group_checks_all_receipts_in_a_bounded_number_of_reads(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, split: bool
    ) -> None:
        if split:
            monkeypatch.setattr(result_payloads, "PUBLICATION_RECEIPT_PAGE_SIZE", 1)
        run_id = writer.leader.run_id
        members = writer.sink_members(same_payload=split)
        assert (members[0].payload_hash == members[1].payload_hash) is split
        request = _pipeline_request(run_id, "sink", members, replacing_target=True)
        effect = writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        assert len(writer.factory.execution.sink_effects.get_members(effect.effect_id)) == 2
        with writer.db.connection() as conn:
            statements: list[str] = []

            @event.listens_for(conn, "before_cursor_execute")
            def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
                statements.append(statement)

            result_payloads.require_sink_members_on(conn, run_id=run_id, effect_id=effect.effect_id)
            # Run, membership and group plus at most seven reads per receipt page.
            pages = 2 if split else 1
            assert 0 < len(statements) <= 3 + 7 * pages

        _omit(writer.db, "sink_effect_members", canonical_json((effect.effect_id, 1)))
        with writer.db.connection() as conn:
            result_payloads.require_sink_members_on(conn, run_id=run_id, effect_id=effect.effect_id, ordinal=0)
            with pytest.raises(PayloadPublicationDiscrepancy):
                result_payloads.require_sink_members_on(conn, run_id=run_id, effect_id=effect.effect_id)

    def test_every_place_of_a_two_page_reservation_is_checked(self, writer: _Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        """102 members: the first, a middle and the last place of a page, and both sides of the page border."""
        places = (0, 50, 99, 100, 101)
        members = writer.sink_members(count=102)
        effects = writer.factory.execution.sink_effects
        request = _pipeline_request(writer.leader.run_id, "sink", members)
        acquire = SinkPayloads.acquire
        for place in places:

            def spoiled(*args: Any, place: int = place, **kwargs: Any) -> SinkPayloads | None:
                payloads = acquire(*args, **kwargs)
                assert payloads is not None
                digest = members[place].payload_hash
                hold = payloads.holds[digest]
                wrong = replace(hold.sealed, members=(replace(hold.sealed.members[0], incarnation=2),))
                return replace(payloads, holds={**payloads.holds, digest: replace(hold, sealed=wrong)})

            monkeypatch.setattr(SinkPayloads, "acquire", spoiled)
            with pytest.raises(PayloadAttemptError, match="Payload seal does not match acquisition"):
                effects.reserve(request, coordination_token=writer.leader)
            _nothing_reserved(writer.db)
        monkeypatch.setattr(SinkPayloads, "acquire", acquire)
        effect = effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        roles = _roles(writer.db, "sink_effect_members")
        assert roles == {
            (canonical_json((effect.effect_id, ordinal)), "payload_hash", member.payload_hash, False, 0)
            for ordinal, member in enumerate(members)
        }

        # A new process confirms all 102 earlier publications, and one damaged record at any place stops it.
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None
        p = payload_publications_table.c
        unlike, missing = "does not match the prior publication", "members differ from the prior publication"
        for table, change, refusal in (
            (payload_declarations_table, "delete", unlike),
            (payload_obligations_table, "delete", missing),
            (payload_publications_table, "update", unlike),
        ):
            drop = f"DROP TRIGGER trg_{table.name}_{change}"
            with writer.db.write_connection() as conn:
                conn.exec_driver_sql(drop if conn.dialect.name == "sqlite" else f"{drop} ON {table.name}")
            for place in places:
                key = canonical_json((effect.effect_id, place))
                with _unreferenced(writer.db) as conn:
                    identity = conn.scalars(
                        select(p.publication_id).where(p.owner_table == "sink_effect_members", p.owner_key == key)
                    ).one()
                    damaged = table.c.publication_id == identity
                    kept = conn.execute(select(table).where(damaged)).mappings().one()
                    conn.execute(
                        table.delete().where(damaged) if change == "delete" else table.update().where(damaged).values(owner_key="x")
                    )
                with pytest.raises(PayloadPublicationDiscrepancy, match=refusal):
                    writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
                with _unreferenced(writer.db) as conn:
                    conn.execute(table.insert().values(**kept) if change == "delete" else table.update().where(damaged).values(**kept))
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None

    @pytest.mark.parametrize("ending", ["seat-lost", "process-ends"])
    def test_a_reservation_that_stops_between_two_pages_leaves_nothing(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, ending: str
    ) -> None:
        members = writer.sink_members(count=102)
        effects = writer.factory.execution.sink_effects
        request = _pipeline_request(writer.leader.run_id, "sink", members)
        publish = result_payloads.publish_page_on
        pages: list[int] = []

        def stop_after_the_first(conn: Connection, page: Sequence[RunPayloadPublication]) -> None:
            publish(conn, page)
            pages.append(len(page))
            if len(pages) == 1 and ending == "process-ends":
                raise KeyboardInterrupt
            if len(pages) == 1:
                seat = run_coordination_table
                conn.execute(seat.update().where(seat.c.run_id == writer.leader.run_id).values(leader_epoch=seat.c.leader_epoch + 1))

        monkeypatch.setattr(result_payloads, "publish_page_on", stop_after_the_first)
        with pytest.raises(KeyboardInterrupt if ending == "process-ends" else PayloadAuthorityError):
            effects.reserve(request, coordination_token=writer.leader)
        assert pages == [100]
        _nothing_reserved(writer.db)
        monkeypatch.setattr(result_payloads, "publish_page_on", publish)
        effect = writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        assert len(_roles(writer.db, "sink_effect_members")) == 102

    @pytest.mark.parametrize("page", [0, 1], ids=["first-page", "later-page"])
    @pytest.mark.parametrize("stale", ["seal", "seat"])
    def test_a_retried_reservation_proves_its_authority_and_its_fresh_seals_on_every_page(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, stale: str, page: int
    ) -> None:
        """The earlier publications all match, so only the proof of the confirming writer can refuse."""
        members = writer.sink_members(count=102)
        request = _pipeline_request(writer.leader.run_id, "sink", members)
        reserved = writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert reserved is not None
        before = _supplied(writer.db), _roles(writer.db, "sink_effect_members")
        acquire, confirm = SinkPayloads.acquire, result_payloads.require_prior_page_on
        pages: list[int] = []

        def spoiled(*args: Any, **kwargs: Any) -> SinkPayloads | None:
            payloads = acquire(*args, **kwargs)
            assert payloads is not None
            digest = members[(0, 101)[page]].payload_hash
            hold = payloads.holds[digest]
            wrong = replace(hold.sealed, members=(replace(hold.sealed.members[0], incarnation=2),))
            return replace(payloads, holds={**payloads.holds, digest: replace(hold, sealed=wrong)})

        def moved(conn: Connection, publications: Sequence[RunPayloadPublication]) -> None:
            if len(pages) == page:
                seat = run_coordination_table
                conn.execute(seat.update().where(seat.c.run_id == writer.leader.run_id).values(leader_epoch=seat.c.leader_epoch + 1))
            pages.append(len(publications))
            confirm(conn, publications)

        if stale == "seal":
            monkeypatch.setattr(SinkPayloads, "acquire", spoiled)
        else:
            monkeypatch.setattr(result_payloads, "require_prior_page_on", moved)
        with pytest.raises(PayloadAttemptError if stale == "seal" else PayloadAuthorityError):
            writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
        assert stale == "seal" or pages == [100, 2][: page + 1]
        assert (_supplied(writer.db), _roles(writer.db, "sink_effect_members")) == before
        monkeypatch.undo()
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None

    def test_a_retried_reservation_compares_every_member_record_and_every_receipt(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """102 confirmed members: a changed member record, or a receipt its seals do not give, at any place stops the retry."""
        places = (0, 50, 99, 100, 101)
        members = writer.sink_members(count=102)
        request = _pipeline_request(writer.leader.run_id, "sink", members)
        effect = writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        with writer.db.write_connection() as conn:
            drop = f"DROP TRIGGER trg_{payload_obligations_table.name}_update"
            conn.exec_driver_sql(drop if conn.dialect.name == "sqlite" else f"{drop} ON {payload_obligations_table.name}")
        p, stored = payload_publications_table.c, payload_obligations_table
        changes = (
            ({"critical": True}, "does not match the prior publication"),
            ({"sha256": "0" * 64}, "members differ from the prior publication"),
        )
        for place in places:
            key = canonical_json((effect.effect_id, place))
            for change, refusal in changes:
                with _unreferenced(writer.db) as conn:
                    identity = conn.scalars(
                        select(p.publication_id).where(p.owner_table == "sink_effect_members", p.owner_key == key)
                    ).one()
                    damaged = stored.c.publication_id == identity
                    kept = conn.execute(select(stored).where(damaged)).mappings().one()
                    conn.execute(stored.update().where(damaged).values(**change))
                with pytest.raises(PayloadPublicationDiscrepancy, match=refusal):
                    writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
                with _unreferenced(writer.db) as conn:
                    conn.execute(stored.update().where(damaged).values(**kept))

        confirm = result_payloads.require_prior_page_on
        for place in places:
            seen: list[int] = []

            def foreign(
                conn: Connection, publications: Sequence[RunPayloadPublication], *, place: int = place, seen: list[int] = seen
            ) -> None:
                page = list(publications)
                at = place - sum(seen)
                seen.append(len(page))
                if 0 <= at < len(page):
                    # The stored record names the original attempt, so only the derivation can notice this one.
                    (member,) = page[at].receipt.obligations
                    receipt = replace(page[at].receipt, obligations=(replace(member, attempt_id="f" * 32),))
                    page[at] = replace(page[at], receipt=receipt)
                confirm(conn, page)

            monkeypatch.setattr(result_payloads, "require_prior_page_on", foreign)
            with pytest.raises(PayloadPublicationError, match="Unexpected RUN publication receipt"):
                writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
        monkeypatch.undo()
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None

    def test_a_page_takes_the_publications_of_one_writer(self, writer: _Writer) -> None:
        """The authority is proven once for a page, so it may not carry another writer's publication."""
        resumed = writer.resume().payload_store
        assert isinstance(resumed, RunPayloadStore)
        digest = writer.store.store(b"shared")
        page = tuple(
            store.prepare(
                (PayloadAssociation("payload_hash", digest, False),),
                hold=store.journal_hold(refs=(digest,)),
                owner_table="sink_effect_members",
                owner_key=str(place),
                publication_id=str(place),
                operation_id=str(place),
            )
            for place, store in enumerate((writer.store, resumed))
        )
        for paged in (publish_page_on, require_prior_page_on):
            with (
                fenced_leader_transaction(writer.db.engine, token=writer.leader, window_seconds=300, verb="publish") as conn,
                pytest.raises(PayloadAuthorityError, match="one payload writer"),
            ):
                paged(conn, page)
        assert _roles(writer.db, "sink_effect_members") == set()

    def test_a_reservation_sends_statements_per_page_and_not_per_member(self, writer: _Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        reserve = SinkEffectReservation._reserve_pipeline_locked
        sent: list[int] = []

        def counted(self: SinkEffectReservation, conn: Connection, *args: Any, **kwargs: Any) -> Any:
            with record_statement_binds() as statements:
                result = reserve(self, conn, *args, **kwargs)
            sent.append(statements.executions)
            return result

        monkeypatch.setattr(SinkEffectReservation, "_reserve_pipeline_locked", counted)
        members = writer.sink_members(count=102)
        run_id = writer.leader.run_id
        for group in (members[:2], members[2:102]):
            effect = writer.factory.execution.sink_effects.reserve(
                _pipeline_request(run_id, "sink", group), coordination_token=writer.leader
            ).new_effect
            assert effect is not None
        two, hundred = sent
        assert 0 < two == hundred

    def test_cold_sink_recovery_rechecks_member_before_retrieval(self, writer: _Writer) -> None:
        request = _pipeline_request(writer.leader.run_id, "sink", writer.sink_members(), replacing_target=True)
        effect = writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        durable = writer.factory.execution.sink_effects.get_members(effect.effect_id)[0]
        coordinator = SinkEffectCoordinator(factory=writer.resume(), worker_id=writer.leader.worker_id, coordination_token=writer.leader)
        assert coordinator._hydrate_member(durable).row == {"ordinal": 0}
        _omit(writer.db, "sink_effect_members", canonical_json((durable.effect_id, durable.ordinal)))
        with pytest.raises(PayloadPublicationDiscrepancy):
            coordinator._hydrate_member(durable)

    def test_sink_execution_refuses_a_different_payload_for_the_same_token(self, writer: _Writer) -> None:
        leader = writer.leader
        members = writer.sink_members()
        request = _execution_request(leader.run_id, "sink", members)
        other = replace(members[0], row=members[1].row, payload_hash=members[1].payload_hash)
        assert isinstance(request.effect_input, SinkEffectPipelineMembersInput)
        changed = replace(request, effect_input=replace(request.effect_input, members=(other, members[1])))
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        coordinator = SinkEffectCoordinator(factory=writer.factory, worker_id=leader.worker_id, coordination_token=leader)
        with pytest.raises(LandscapeRecordError, match="payload"):
            coordinator.execute(changed, sink)
        assert _roles(writer.db, "sink_effect_members") == set()
        assert sink.inspect_calls == sink.commit_calls == 0
        coordinator.execute(request, sink)
        assert target.published_rows == [[{"ordinal": 0}, {"ordinal": 1}]]

    def test_aggregation_publishes_envelopes_and_dependencies_and_checks_prior(self, writer: _Writer) -> None:
        writer.start_batch()
        ref = writer.store.store(b"newly routed")
        first = writer.complete(writer.factory, ref)
        assert _roles(writer.db, "aggregation_result_outputs") == {
            (canonical_json((_BATCH, ordinal)), field, digest, critical, 0)
            for ordinal, output in enumerate(first.output_refs)
            for field, digest, critical in (("token_data_ref", output, False), ('["scalar","reader","blob_ref",null]', ref, True))
        }
        before = _supplied(writer.db)
        assert writer.complete(writer.resume(), ref) == first
        with pytest.raises(AuditIntegrityError, match="retry diverges"):
            writer.complete(writer.resume(), "9" * 64)
        assert _supplied(writer.db) == before
        _omit(writer.db, "aggregation_result_outputs", canonical_json((_BATCH, 1)))
        with pytest.raises(PayloadPublicationDiscrepancy):
            writer.complete(writer.resume(), ref)

    def test_cold_aggregation_reads_only_current_exact_output_and_dependencies(self, writer: _Writer) -> None:
        writer.start_batch()
        routed = writer.store.store(b"newly routed")
        receipt = writer.complete(writer.factory, routed)
        ref = receipt.output_refs[1]
        store = writer.resume().payload_store
        assert isinstance(store, RunPayloadStore)
        with pytest.raises(PayloadAuthorityError):
            store.retrieve(ref)
        with pytest.raises(PayloadPublicationDiscrepancy):
            result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 0))
        proof = result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 1))
        assert store.retrieve(ref) == writer.store.retrieve(ref)
        with pytest.raises(PayloadPublicationDiscrepancy):
            proof.require_dependencies(PipelineRow({"ordinal": 1, "blob_ref": "a" * 64}, _CONTRACT))
        proof.require_dependencies(PipelineRow({"ordinal": 1, "blob_ref": routed}, _CONTRACT))
        assert store.retrieve(routed) == b"newly routed"
        _omit(writer.db, "aggregation_result_outputs", canonical_json((_BATCH, 1)))
        with pytest.raises(PayloadPublicationDiscrepancy):
            result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 1))

    @pytest.mark.parametrize("omit", ["expanded", "coalesced", "effect"])
    def test_cold_barrier_child_reads_require_token_and_any_coalesce_effect(
        self, ledger_db: LandscapeDB, tmp_path: Path, omit: str
    ) -> None:
        path = _Path.EXPAND if omit == "expanded" else _Path.COALESCE
        drive = _prepare(ledger_db, tmp_path, path)
        child = drive.perform(drive.factory, drive.digest).token_ids[-1]
        with ledger_db.read_only_connection() as conn:
            token, effect = tokens_table.c, coalesce_effects_table.c
            ref = conn.execute(select(token.token_data_ref).where(token.token_id == child)).scalar_one()
            effect_id = conn.execute(select(effect.effect_id).where(effect.result_token_id == child)).scalar_one_or_none()
        assert (effect_id is not None) == (path is _Path.COALESCE)
        store = drive.resume().payload_store
        assert isinstance(store, RunPayloadStore)
        with pytest.raises(PayloadAuthorityError):
            store.retrieve(ref)
        proof = result_payloads.hold_barrier_output(store, node_id=path.value, digest=ref, token_id=child, coalesce_effect_id=effect_id)
        assert store.retrieve(ref)
        proof.require_dependencies(PipelineRow({"blob_ref": drive.digest}, _CONTRACT))
        assert store.retrieve(drive.digest) == b"routed"
        if omit == "effect":
            assert effect_id is not None
            _omit(ledger_db, "coalesce_effects", effect_id)
        else:
            _omit(ledger_db, "tokens", child)
        with pytest.raises(PayloadPublicationDiscrepancy):
            result_payloads.hold_barrier_output(store, node_id=path.value, digest=ref, token_id=child, coalesce_effect_id=effect_id)

    @pytest.mark.parametrize("registered_later", [False, True])
    def test_aggregation_completes_with_a_refused_reference(self, writer: _Writer, registered_later: bool) -> None:
        late = b"registered after the batch"
        absent = sha256(late).hexdigest()
        writer.start_batch()
        writer.complete(writer.factory, absent)
        if registered_later:
            assert writer.store.store(late) == absent
        # A retry recovers the same receipt. It neither adopts the bytes nor refuses them again.
        writer.complete(writer.factory, absent)
        with writer.db.connection() as conn:
            outputs = conn.execute(select(aggregation_result_outputs_table)).all()
            fields = conn.scalars(
                select(payload_associations_table.c.field_name)
                .join(
                    payload_publications_table, payload_publications_table.c.publication_id == payload_associations_table.c.publication_id
                )
                .where(payload_publications_table.c.owner_table == "aggregation_result_outputs")
            ).all()
            decision = conn.execute(
                select(payload_audit_events_table).where(payload_audit_events_table.c.operation_id.startswith("refuse:"))
            ).one()
        assert len(outputs) == 2 and fields == ["token_data_ref"] * 2
        assert decision.sha256 == absent
        cold = RunPayloadStore.resume(writer.db, binding=writer.store.binding, token=writer.leader, dependencies=writer.store.dependencies)
        proof = result_payloads.hold_barrier_output(
            cold, node_id="aggregate", digest=outputs[1].token_data_ref, aggregation_slot=(_BATCH, outputs[1].ordinal)
        )
        proof.require_dependencies(PipelineRow({"blob_ref": absent}, _CONTRACT))
        with pytest.raises(PayloadPublicationDiscrepancy):
            proof.require_dependencies(PipelineRow({"blob_ref": sha256(b"never refused").hexdigest()}, _CONTRACT))

    @pytest.mark.parametrize("sink", [False, True], ids=["aggregation", "sink"])
    def test_agreement_with_stored_role_is_required_before_owner_commit(self, writer: _Writer, sink: bool) -> None:
        if sink:
            request = _pipeline_request(writer.leader.run_id, "sink", writer.sink_members())
            owner = sink_effects_table
            table, field, key = "sink_effect_members", "payload_hash", "effect_id"
        else:
            writer.start_batch()
            digest = writer.store.store(b"route")
            owner = aggregation_results_table
            table, field, key = "aggregation_result_outputs", "token_data_ref", "batch_id"
        # An AFTER trigger keeps both the insertion count and RETURNING
        # unchanged. The committed association must match actual state.
        rewrite = f"UPDATE {table} SET {field} = '{'0' * 64}' WHERE {key} = NEW.{key} AND ordinal = 1"
        with writer.db.write_connection() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql(
                    f"CREATE FUNCTION rewrite_ref() RETURNS trigger AS $$ BEGIN {rewrite}; RETURN NEW; END; $$ LANGUAGE plpgsql"
                )
                conn.exec_driver_sql(
                    f"CREATE TRIGGER rewrite_ref AFTER INSERT ON {table} FOR EACH ROW WHEN (NEW.ordinal = 1) EXECUTE FUNCTION rewrite_ref()"
                )
            else:
                conn.exec_driver_sql(f"CREATE TRIGGER rewrite_ref AFTER INSERT ON {table} WHEN NEW.ordinal = 1 BEGIN {rewrite}; END")
        with pytest.raises(AuditIntegrityError, match="payload"):
            if sink:
                writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader)
            else:
                writer.complete(writer.factory, digest)
        assert _roles(writer.db, table) == set()
        with writer.db.connection() as conn:
            assert conn.execute(select(owner)).all() == []

    @pytest.mark.parametrize("stage", ["planned", "truncated", "intent", "intent_retry", "member", "member_retry", "returned", "finalized"])
    def test_sink_transition_and_retry_recheck_the_published_members(self, writer: _Writer, stage: str) -> None:
        effects = writer.factory.execution.sink_effects
        members = writer.sink_members()
        leader = writer.leader
        effect = effects.reserve(_pipeline_request(leader.run_id, "sink", members), coordination_token=leader).new_effect
        assert effect is not None
        ttl = timedelta(seconds=90)
        claim = effects.claim_preparation(effect.effect_id, owner="worker-a", ttl=ttl, coordination_token=leader)
        descriptor = _descriptor()
        plan = SinkEffectPlan(
            effect_id=effect.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED,
            inspection_mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            target=descriptor.path_or_uri,
            plan_hash="a" * 64,
            payload_hash="b" * 64,
            expected_descriptor=descriptor,
            safe_evidence={"inspection_reference": "no-inspection-required:v1"},
        )
        effects.complete_plan(effect.effect_id, plan, claim=claim, coordination_token=leader)
        key = canonical_json((effect.effect_id, 1))
        if stage in {"planned", "truncated"}:
            if stage == "truncated":
                with writer.db.write_connection() as conn:
                    m = sink_effect_members_table
                    assert conn.execute(m.delete().where(m.c.effect_id == effect.effect_id, m.c.ordinal == 1)).rowcount == 1
            else:
                _omit(writer.db, "sink_effect_members", key)
            with pytest.raises(PayloadPublicationDiscrepancy):
                effects.complete_plan(effect.effect_id, plan, claim=claim, coordination_token=leader)
            return
        lease = effects.acquire_lease(effect.effect_id, owner="worker-a", ttl=ttl, coordination_token=leader)
        if stage in {"intent", "intent_retry"}:
            intent = SinkEffectAttemptRequest(
                effect_id=effect.effect_id,
                member_ordinal=1,
                generation=lease.generation,
                action=SinkEffectAttemptAction.COMMIT,
                call_kind=CallType.FILESYSTEM,
                request_hash="f" * 64,
            )
            if stage == "intent_retry":
                effects.begin_attempt(intent, coordination_token=leader)
            _omit(writer.db, "sink_effect_members", key)
            with pytest.raises(PayloadPublicationDiscrepancy):
                effects.begin_attempt(intent, coordination_token=leader)
            with writer.db.connection() as conn:
                assert len(conn.execute(select(sink_effect_attempts_table)).all()) == int(stage == "intent_retry")
            return
        if stage in {"member", "member_retry"}:
            result = SinkEffectCommitResult(
                descriptor=descriptor, evidence={"result": "exact"}, accepted_ordinals=(0,), diverted_ordinals=()
            )
            attempt = _returned_member_attempt(
                writer.factory, effect, lease, result, action=SinkEffectAttemptAction.COMMIT, request_hash="c" * 64
            )
            if stage == "member_retry":
                effects.complete_member_result(attempt.attempt_id, result, lease=lease, coordination_token=leader)
            _omit(writer.db, "sink_effect_members", canonical_json((effect.effect_id, 0)))
            with pytest.raises(PayloadPublicationDiscrepancy):
                effects.complete_member_result(attempt.attempt_id, result, lease=lease, coordination_token=leader)
            with writer.db.connection() as conn:
                m = sink_effect_members_table.c
                state = conn.scalar(select(m.member_state).where(m.ordinal == 0))
                assert state == (SinkEffectState.FINALIZED.value if stage == "member_retry" else SinkEffectState.IN_FLIGHT.value)
            return
        request = _request(writer.factory, effect, members, lease)
        if stage == "returned":
            _omit(writer.db, "sink_effect_members", key)
            with pytest.raises(PayloadPublicationDiscrepancy):
                effects.finalize(request, coordination_token=leader)
            assert writer.factory.execution.get_node_state("sink-0").status is NodeStateStatus.OPEN
            return
        first = effects.finalize(request, coordination_token=leader)
        assert effects.finalize(request, coordination_token=leader) == first
        with writer.db.connection() as conn:
            assert conn.scalar(select(sink_effect_members_table.c.member_effect_id).where(sink_effect_members_table.c.ordinal == 1))
        _omit(writer.db, "sink_effect_members", key)
        with pytest.raises(PayloadPublicationDiscrepancy):
            effects.finalize(request, coordination_token=leader)


class TestSQLiteResults(ResultPayloadCases):
    """File-backed SQLite with actual payload bindings."""

    def test_repeated_batch_never_replaces_a_lost_decision_with_a_members(self, writer: _Writer) -> None:
        """The first commit continued the member's refusal under the output's own row. Its loss is damage."""
        absent = sha256(b"never registered").hexdigest()
        writer.factory.scheduler.enqueue_ready(
            member_token=writer.leader.membership,
            token_id="tok-1",
            row_id="row-1",
            node_id="reader",
            step_index=2,
            ingest_sequence=1,
            row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow({"blob_ref": absent}, _CONTRACT)),
        )
        writer.start_batch()
        writer.complete(writer.factory, absent)
        writer.complete(writer.resume(), absent)
        events = payload_audit_events_table

        def decided() -> dict[str, str]:
            with writer.db.read_only_connection() as conn:
                found = conn.execute(select(events.c.event_id, events.c.evidence_json).where(events.c.operation_id.startswith("refuse:")))
                return {json.loads(row.evidence_json)["row_id"]: row.event_id for row in found}

        before = decided()
        assert before.keys() == {"row-0", "row-1"}
        with writer.db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_audit_events_delete")
            assert conn.execute(events.delete().where(events.c.event_id == before["row-0"])).rowcount == 1
        with pytest.raises(PayloadUnregisteredError):
            writer.complete(writer.resume(), absent)
        assert decided().keys() == {"row-1"}
