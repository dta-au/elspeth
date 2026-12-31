"""Sink and aggregation result claims through real RUNNABLE writers and registered storage."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, event, func, select

from elspeth.contracts import (
    CallType,
    NodeStateStatus,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    SinkEffectAttemptAction,
    SinkEffectAttemptRequest,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionMode,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectState,
)
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution import result_payloads
from elspeth.core.landscape.execution.result_payloads import SinkPayloads
from elspeth.core.landscape.execution.sink_effect_reservation import SinkEffectReservation
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    aggregation_result_outputs_table,
    aggregation_results_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    payload_refusals_table,
    payload_uses_table,
    run_coordination_table,
    sink_effect_attempts_table,
    sink_effect_members_table,
    sink_effects_table,
    tokens_table,
)
from elspeth.core.payload_ledger.row_references import settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import record_statement_binds
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.payload_results import _BATCH, _CONTRACT, _Writer
from tests.fixtures.payload_results import result_writer as result_writer
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.landscape.test_sink_effect_finalization import _descriptor, _request
from tests.unit.core.landscape.test_sink_effect_lifecycle import _returned_member_attempt
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_request
from tests.unit.core.landscape.test_token_payload_controls import _Path, _prepare
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request


def _uses(db: LandscapeDB) -> set[tuple[str, str, str, str, str, str]]:
    from tests.fixtures.run_payload_admission import _RUN

    return owner_uses(db, "RUN", _RUN)


def _omit(db: LandscapeDB, table: str, key: str) -> None:
    from tests.fixtures.run_payload_admission import _RUN

    field = "payload_hash" if table == "sink_effect_members" else "token_data_ref"
    site = stable_hash((_RUN, table, key)) + stable_hash(field)
    with db.write_connection() as conn:
        conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_delete" + (" ON payload_uses" if conn.dialect.name == "postgresql" else ""))
        assert conn.execute(payload_uses_table.delete().where(payload_uses_table.c.site == site)).rowcount == 1


def _outputs(blob: str) -> tuple[str, ...]:
    return tuple(
        sha256(
            checkpoint_dumps({"data": {"blob_ref": blob, "ordinal": i}, "contract": _CONTRACT.to_checkpoint_format()}).encode()
        ).hexdigest()
        for i in range(2)
    )


def _nothing_reserved(db: LandscapeDB) -> None:
    with db.read_only_connection() as conn:
        for table in (sink_effects_table, sink_effect_members_table):
            assert conn.scalar(select(func.count()).select_from(table)) == 0
    assert not any(u[4].endswith(stable_hash("payload_hash")) for u in _uses(db))


class ResultPayloadCases:
    def test_sink_rebatch_binds_actual_dense_member_ids_and_reuses_published_bytes(self, writer: _Writer) -> None:
        members = writer.sink_members()
        run = writer.leader.run_id
        effects = writer.factory.execution.sink_effects
        baseline = _uses(writer.db)
        first = effects.reserve(_pipeline_request(run, "sink", members[:1]), coordination_token=writer.leader)
        assert first.new_effect is not None
        before = _uses(writer.db)
        request = _pipeline_request(run, "sink", members)
        second = effects.reserve(request, coordination_token=writer.leader)
        assert second.open_effect_ids == (first.new_effect.effect_id,)
        assert second.new_effect is not None
        durable = (*effects.get_members(first.new_effect.effect_id), *effects.get_members(second.new_effect.effect_id))
        assert [r.ordinal for r in durable] == [0, 0]
        assert [r.payload_hash for r in durable] == [stable_hash({"ordinal": i}) for i in range(2)]
        assert _uses(writer.db) == baseline | writer.expected_sink_uses(
            durable[0].effect_id, [stable_hash({"ordinal": 0})]
        ) | writer.expected_sink_uses(durable[1].effect_id, [stable_hash({"ordinal": 1})])
        current = _uses(writer.db)
        assert len(current - before) == 1
        replay = writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
        assert replay.new_effect is None
        assert set(replay.open_effect_ids) == {r.effect_id for r in durable}
        assert _uses(writer.db) == current
        _omit(writer.db, "sink_effect_members", canonical_json((durable[-1].effect_id, 0)))
        with pytest.raises(AuditIntegrityError):
            writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)

    @pytest.mark.parametrize("split", [False, True], ids=["one-page", "repeated-payload-across-pages"])
    def test_sink_group_checks_all_receipts_in_a_bounded_number_of_reads(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, split: bool
    ) -> None:
        run_id = writer.leader.run_id
        members = writer.sink_members(count=102 if split else 2, same_payload=split)
        baseline = _uses(writer.db)
        assert (members[0].payload_hash == members[1].payload_hash) is split
        request = _pipeline_request(run_id, "sink", members, replacing_target=True)
        effect = writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        assert len(writer.factory.execution.sink_effects.get_members(effect.effect_id)) == len(members)
        assert _uses(writer.db) == baseline | writer.expected_sink_uses(
            effect.effect_id, [stable_hash({"ordinal": 0 if split else i}) for i in range(len(members))]
        )
        with writer.db.connection() as conn:
            statements: list[str] = []

            @event.listens_for(conn, "before_cursor_execute")
            def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
                statements.append(statement)

            result_payloads.require_sink_members_on(conn, run_id=run_id, effect_id=effect.effect_id)
            # Run, membership and group plus at most seven reads per receipt page.
            pages = 2 if split else 1
            assert 0 < len(statements) <= 3 + pages

        _omit(writer.db, "sink_effect_members", canonical_json((effect.effect_id, 1)))
        with writer.db.connection() as conn:
            result_payloads.require_sink_members_on(conn, run_id=run_id, effect_id=effect.effect_id, ordinal=0)
            with pytest.raises(AuditIntegrityError):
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
                return replace(payloads, digests=payloads.digests - {digest})

            monkeypatch.setattr(SinkPayloads, "acquire", spoiled)
            with pytest.raises(AuditIntegrityError, match="Unverified sink payload"):
                effects.reserve(request, coordination_token=writer.leader)
            _nothing_reserved(writer.db)
        monkeypatch.setattr(SinkPayloads, "acquire", acquire)
        effect = effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        expected = writer.expected_sink_uses(effect.effect_id, [stable_hash({"ordinal": i}) for i in range(102)])
        assert {u for u in _uses(writer.db) if u[4].endswith(stable_hash("payload_hash"))} == expected
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None
        u = payload_uses_table
        with writer.db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_update" + (" ON payload_uses" if conn.dialect.name == "postgresql" else ""))
        for place in places:
            key = canonical_json((effect.effect_id, place))
            site = stable_hash((writer.leader.run_id, "sink_effect_members", key)) + stable_hash("payload_hash")
            with writer.db.write_connection() as conn:
                assert conn.execute(u.update().where(u.c.site == site).values(digest=members[(place + 1) % 102].payload_hash)).rowcount == 1
            with pytest.raises(AuditIntegrityError, match="site"):
                writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader)
            with writer.db.write_connection() as conn:
                assert conn.execute(u.update().where(u.c.site == site).values(digest=members[place].payload_hash)).rowcount == 1
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None

    @pytest.mark.parametrize("ending", ["seat-lost", "process-ends"])
    def test_a_reservation_that_stops_between_two_pages_leaves_nothing(
        self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, ending: str
    ) -> None:
        members = writer.sink_members(count=102)
        effects = writer.factory.execution.sink_effects
        request = _pipeline_request(writer.leader.run_id, "sink", members)
        pages = []
        baseline = _uses(writer.db)

        def stop_after_the_first(conn, store, page, *, prior):
            settle_on(conn, store, page, prior=prior)
            pages.append(len(page))
            if ending == "process-ends":
                raise KeyboardInterrupt
            seat = run_coordination_table
            conn.execute(seat.update().values(leader_epoch=seat.c.leader_epoch + 1))

        with monkeypatch.context() as patch:
            patch.setattr(result_payloads, "settle_on", stop_after_the_first)
            with pytest.raises(KeyboardInterrupt if ending == "process-ends" else PayloadAuthorityError):
                effects.reserve(request, coordination_token=writer.leader)
        assert _uses(writer.db) == baseline
        assert pages == [100]
        _nothing_reserved(writer.db)
        effect = writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect
        assert effect is not None
        assert _uses(writer.db) == baseline | writer.expected_sink_uses(effect.effect_id, [stable_hash({"ordinal": i}) for i in range(102)])

    @pytest.mark.parametrize("page", [0, 1])
    def test_retry_checks_current_writer_on_each_page(self, writer: _Writer, monkeypatch: pytest.MonkeyPatch, page: int) -> None:
        request = _pipeline_request(writer.leader.run_id, "sink", writer.sink_members(count=102))
        assert writer.factory.execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is not None
        before = _uses(writer.db)
        calls: list[bool] = []
        check = RunPayloadStore.require_read_authority_on

        def move(self, conn: Connection) -> None:
            # Acquisition also validates the pages on a read-only connection.
            if WRITE_INTENT_OPTION not in conn.get_execution_options():
                check(self, conn)
                return
            if len(calls) == page:
                seat = run_coordination_table
                conn.execute(seat.update().values(leader_epoch=seat.c.leader_epoch + 1))
            calls.append(True)
            check(self, conn)

        fresh = writer.resume()
        with monkeypatch.context() as patch:
            patch.setattr(RunPayloadStore, "require_read_authority_on", move)
            with pytest.raises(PayloadAuthorityError):
                fresh.execution.sink_effects.reserve(request, coordination_token=writer.leader)
        assert len(calls) == page + 1
        assert _uses(writer.db) == before
        assert writer.resume().execution.sink_effects.reserve(request, coordination_token=writer.leader).new_effect is None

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
        with pytest.raises(AuditIntegrityError):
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
        _nothing_reserved(writer.db)
        assert sink.inspect_calls == sink.commit_calls == 0
        coordinator.execute(request, sink)
        assert target.published_rows == [[{"ordinal": 0}, {"ordinal": 1}]]

    def test_aggregation_publishes_envelopes_and_dependencies_and_checks_prior(self, writer: _Writer) -> None:
        writer.start_batch()
        ref = writer.store.store(b"newly routed")
        baseline = _uses(writer.db)
        first = writer.complete(writer.factory, ref)
        assert tuple(first.output_refs) == _outputs(ref)
        assert _uses(writer.db) == baseline | writer.expected_outputs(_outputs(ref), ref)
        before = _uses(writer.db)
        assert writer.complete(writer.resume(), ref) == first
        with pytest.raises(AuditIntegrityError, match="retry diverges"):
            writer.complete(writer.resume(), "9" * 64)
        assert _uses(writer.db) == before
        _omit(writer.db, "aggregation_result_outputs", canonical_json((_BATCH, 1)))
        with pytest.raises(AuditIntegrityError):
            writer.complete(writer.resume(), ref)

    def test_cold_aggregation_reads_only_current_exact_output_and_dependencies(self, writer: _Writer) -> None:
        writer.start_batch()
        routed = writer.store.store(b"newly routed")
        receipt = writer.complete(writer.factory, routed)
        ref = receipt.output_refs[1]
        store = writer.resume().payload_store
        assert isinstance(store, RunPayloadStore)
        with pytest.raises(AuditIntegrityError):
            result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 0))
        proof = result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 1))
        assert store.retrieve(ref) == writer.store.retrieve(ref)
        with pytest.raises(AuditIntegrityError):
            proof.require_dependencies(PipelineRow({"ordinal": 1, "blob_ref": "a" * 64}, _CONTRACT))
        proof.require_dependencies(PipelineRow({"ordinal": 1, "blob_ref": routed}, _CONTRACT))
        assert store.retrieve(routed) == b"newly routed"
        _omit(writer.db, "aggregation_result_outputs", canonical_json((_BATCH, 1)))
        with pytest.raises(AuditIntegrityError):
            result_payloads.hold_barrier_output(store, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 1))

    @pytest.mark.parametrize("omit", ["expanded", "coalesced", "effect", "mismatch", "both", "parents", "order"])
    def test_cold_barrier_child_reads_require_token_and_any_coalesce_effect(
        self, ledger_db: LandscapeDB, tmp_path: Path, omit: str
    ) -> None:
        path = _Path.EXPAND if omit == "expanded" else _Path.COALESCE
        drive = _prepare(ledger_db, tmp_path, path, finalize_coalesce=path is _Path.COALESCE)
        child = drive.perform(drive.factory, drive.digest).token_ids[-1]
        with ledger_db.read_only_connection() as conn:
            token, effect = tokens_table.c, coalesce_effects_table.c
            ref = conn.execute(select(token.token_data_ref).where(token.token_id == child)).scalar_one()
            effect_id = conn.execute(select(effect.effect_id).where(effect.result_token_id == child)).scalar_one_or_none()
        assert (effect_id is not None) == (path is _Path.COALESCE)
        store = drive.resume().payload_store
        assert isinstance(store, RunPayloadStore)
        proof = result_payloads.hold_barrier_output(store, node_id=path.value, digest=ref, token_id=child, coalesce_effect_id=effect_id)
        assert store.retrieve(ref)
        proof.require_dependencies(PipelineRow({"blob_ref": drive.digest}, _CONTRACT))
        assert store.retrieve(drive.digest) == b"routed"
        if omit in {"expanded", "coalesced"}:
            _omit(ledger_db, "tokens", child)
        else:
            with ledger_db.write_connection() as conn:
                if omit == "effect":
                    conn.execute(coalesce_effect_members_table.delete())
                    assert conn.execute(coalesce_effects_table.delete()).rowcount == 1
                elif omit in {"parents", "order"}:
                    field = "parent_set_hash" if omit == "parents" else "effect_hash"
                    assert conn.execute(coalesce_effects_table.update().values({field: "a" * 64})).rowcount == 1
                else:
                    assert conn.execute(coalesce_effects_table.update().values(expected_token_data_ref=drive.other)).rowcount == 1
                    if omit == "both":
                        ref = drive.other
                        assert conn.execute(tokens_table.update().where(token.token_id == child).values(token_data_ref=ref)).rowcount == 1
        expected_error = {
            "expanded": "site",
            "coalesced": "site",
            "effect": "Missing completed coalesce receipt or members",
            "mismatch": "Coalesce receipt differs from its result token",
            "both": "Coalesce effect has divergent identity hashes",
            "parents": "Coalesce effect has divergent identity hashes",
            "order": "Coalesce effect has divergent identity hashes",
        }
        with pytest.raises(AuditIntegrityError, match=expected_error[omit]):
            result_payloads.hold_barrier_output(store, node_id=path.value, digest=ref, token_id=child, coalesce_effect_id=effect_id)

    def test_equivalent_values_in_a_different_contract_do_not_replace_a_slot(self, writer: _Writer) -> None:
        writer.start_batch()
        blob = writer.store.store(b"routed")
        writer.complete(writer.factory, blob)
        changed = replace(_CONTRACT, locked=False)
        ref = writer.store.store(
            checkpoint_dumps({"data": {"blob_ref": blob, "ordinal": 1}, "contract": changed.to_checkpoint_format()}).encode()
        )
        assert ref != _outputs(blob)[1]
        out = aggregation_result_outputs_table
        with writer.db.write_connection() as conn:
            assert conn.execute(out.update().where(out.c.ordinal == 1).values(token_data_ref=ref)).rowcount == 1
        fresh = writer.resume().payload_store
        assert isinstance(fresh, RunPayloadStore)
        with pytest.raises(AuditIntegrityError, match="site"):
            result_payloads.hold_barrier_output(fresh, node_id="aggregate", digest=ref, aggregation_slot=(_BATCH, 1))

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
            decision = conn.execute(select(payload_refusals_table)).one()
        expected = writer.expected_outputs(_outputs(absent), absent)
        prefixes = {u[4][:64] for u in expected}
        assert {u for u in _uses(writer.db) if u[4][:64] in prefixes} == {u for u in expected if u[-1] != absent}
        assert len(outputs) == 2 and decision.digest == absent and decision.row_id == "row-0"
        cold = RunPayloadStore.resume(writer.db, binding=writer.store.binding, token=writer.leader, dependencies=writer.store.dependencies)
        proof = result_payloads.hold_barrier_output(
            cold, node_id="aggregate", digest=outputs[1].token_data_ref, aggregation_slot=(_BATCH, outputs[1].ordinal)
        )
        proof.require_dependencies(PipelineRow({"blob_ref": absent}, _CONTRACT))
        with pytest.raises(AuditIntegrityError):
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
        before = _uses(writer.db)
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
        assert _uses(writer.db) == before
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
            with pytest.raises(AuditIntegrityError):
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
            with pytest.raises(AuditIntegrityError):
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
            with pytest.raises(AuditIntegrityError):
                effects.complete_member_result(attempt.attempt_id, result, lease=lease, coordination_token=leader)
            with writer.db.connection() as conn:
                columns = sink_effect_members_table.c
                state = conn.scalar(select(columns.member_state).where(columns.ordinal == 0))
                assert state == (SinkEffectState.FINALIZED.value if stage == "member_retry" else SinkEffectState.IN_FLIGHT.value)
            return
        request = _request(writer.factory, effect, members, lease)
        if stage == "returned":
            _omit(writer.db, "sink_effect_members", key)
            with pytest.raises(AuditIntegrityError):
                effects.finalize(request, coordination_token=leader)
            opened = writer.factory.execution.get_node_state("sink-0")
            assert opened is not None and opened.status is NodeStateStatus.OPEN
            return
        first = effects.finalize(request, coordination_token=leader)
        assert effects.finalize(request, coordination_token=leader) == first
        with writer.db.connection() as conn:
            assert conn.scalar(select(sink_effect_members_table.c.member_effect_id).where(sink_effect_members_table.c.ordinal == 1))
        _omit(writer.db, "sink_effect_members", key)
        with pytest.raises(AuditIntegrityError):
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
        events = payload_refusals_table

        def decided() -> dict[str, str]:
            with writer.db.read_only_connection() as conn:
                return dict(conn.execute(select(events.c.row_id, events.c.decision_key)).tuples().all())

        before = decided()
        assert before.keys() == {"row-0", "row-1"}
        with writer.db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_refusals_delete")
            assert conn.execute(events.delete().where(events.c.decision_key == before["row-0"])).rowcount == 1
        writer.store.store(b"never registered")
        with pytest.raises(AuditIntegrityError, match="site"):
            writer.complete(writer.resume(), absent)
        assert decided().keys() == {"row-1"}
