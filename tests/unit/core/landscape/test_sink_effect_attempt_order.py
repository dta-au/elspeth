"""An output's durable order follows its writer, including retries and recovery."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import event, update
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import CallType
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptRequest,
    SinkEffectAttemptResult,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
)
from elspeth.core.landscape import sink_effect_diagnostics
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.landscape.execution.sink_effect_attempt_results import encode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.export_read_model import ConnectionBoundExportReadModel
from elspeth.core.landscape.exporter import LandscapeExporter, RecorderFactoryExportReadModel
from elspeth.core.landscape.schema import sink_effect_attempts_table
from elspeth.core.landscape.sink_effect_diagnostics import attempt_reference, load_sink_effect_recovery_history
from tests.fixtures.landscape import leader_coordination_token, make_factory
from tests.unit.core.landscape.test_sink_effect_attempt_numbers import _begin, _request
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared
from tests.unit.core.landscape.test_sink_effect_lifecycle import _claim, _plan, _reserved
from tests.unit.core.landscape.test_sink_effect_lifecycle_integrity import _commit_result, _return


@pytest.mark.parametrize("name", ["uq_sink_effect_attempt_ordinal", "ix_sink_effect_open_request"])
def test_reopening_requires_both_attempt_indexes(tmp_path: Path, name: str) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db:
        (index,) = (index for index in sink_effect_attempts_table.indexes if index.name == name)
        index.drop(db.engine)
    with pytest.raises(SchemaCompatibilityError):
        LandscapeDB.from_url(url).close()


@pytest.mark.parametrize("tied", [False, True])
def test_attempt_order_survives_clock_changes(tmp_path: Path, tied: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        effects = factory.execution.sink_effects
        requests = (_request(effect, lease), _request(effect, lease, body="e"))
        clock = datetime(2026, 1, 2, tzinfo=UTC)
        monkeypatch.setattr(sink_effect_lifecycle, "now", lambda: clock)
        ids = []
        for request in requests:
            attempt = _begin(factory, effect, request)
            assert _begin(factory, effect, request) == attempt
            ids.append(attempt.attempt_id)
            effects.mark_response_lost(attempt.attempt_id, coordination_token=token)
            if not tied:
                clock -= timedelta(days=1)
    with LandscapeDB.from_url(url) as db:
        factory = make_factory(db)
        effects = factory.execution.sink_effects
        attempts = effects.get_attempts(effect.effect_id)
        assert [a.attempt_id for a in attempts] == ids
        assert [a.attempt_ordinal for a in attempts] == [0, 1]
        assert attempt_reference(attempts, "check") == f"affected write attempt {ids[1]}"
        history = load_sink_effect_recovery_history(db, effect.effect_id)
        assert history is not None
        assert [(a["attempt_id"], a["attempt_index"]) for a in history.attempts] == list(zip(ids, (0, 1), strict=True))

        def check_reader(reader: RecorderFactoryExportReadModel | ConnectionBoundExportReadModel) -> None:
            assert list(reader.get_sink_effect_attempts_for_run(effect.run_id)) == list(attempts)
            monkeypatch.setattr(reader, "get_sink_effect_attempts_for_run", lambda run_id: attempts[1:])
            exporter = LandscapeExporter(db, read_model=reader)
            records = [r for r in exporter._iter_sink_effect_records(effect.run_id) if r["record_type"] == "sink_effect_attempt"]
            assert records == [history.attempts[1]]

        check_reader(RecorderFactoryExportReadModel(factory))
        with db.connection() as conn:
            check_reader(ConnectionBoundExportReadModel(conn))
        for invalid in (-1, 0, 1.5, None):
            with pytest.raises(IntegrityError), db.write_connection() as conn:
                conn.execute(
                    update(sink_effect_attempts_table)
                    .where(sink_effect_attempts_table.c.attempt_id == ids[1])
                    .values(attempt_ordinal=invalid)
                )


@pytest.mark.parametrize("member", [0, None])
def test_check_after_loss_uses_stored_order(tmp_path: Path, member: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.engine.executors.sink_effects import SinkEffectCoordinator

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=token)
        effects = factory.execution.sink_effects
        commit = replace(_request(effect, lease), member_ordinal=member)
        (held,) = effects.get_open_pipeline_effects(effect.run_id)
        plan = decode_sink_effect_plan(held.plan_json)
        check = replace(commit, action=SinkEffectAttemptAction.RECONCILE, request_hash=sink_effect_diagnostics.reconcile_request_hash(plan))
        clock = datetime(2026, 1, 4, tzinfo=UTC)
        monkeypatch.setattr(sink_effect_lifecycle, "now", lambda: clock)
        effects.mark_response_lost(_begin(factory, effect, commit).attempt_id, coordination_token=token)
        clock -= timedelta(days=1)
        _return(factory, effect, _begin(factory, effect, check), SinkEffectReconcileResult(SinkEffectReconcileKind.NOT_APPLIED))
        clock -= timedelta(days=1)
        lost = effects.mark_response_lost(_begin(factory, effect, commit).attempt_id, coordination_token=token)
        clock -= timedelta(days=1)
        unknown = _begin(factory, effect, check)
        _return(factory, effect, unknown, SinkEffectReconcileResult(SinkEffectReconcileKind.UNKNOWN))
        history = effects.get_attempts(effect.effect_id)
        returned = coordinator._returned_attempt(
            history, action=check.action, request_hash=check.request_hash, after_ordinal=lost.attempt_ordinal, member_ordinal=member
        )
        assert returned is not None
        assert returned[0].kind is SinkEffectReconcileKind.UNKNOWN
        assert returned[1].attempt_id == unknown.attempt_id
        assert attempt_reference(history, unknown.attempt_id) == f"affected write attempt {lost.attempt_id}"
        diagnostics = load_sink_effect_recovery_history(db, effect.effect_id)
        assert diagnostics is not None and diagnostics.uncertain_member_ordinals == (0,)
        monkeypatch.setattr(sink_effect_diagnostics, "_output_name", lambda node_id: "output")
        rebuilt = sink_effect_diagnostics.recover_uncertain_writes(db, [held])
        assert rebuilt is not None and f"affected write attempt {lost.attempt_id}" in rebuilt


def test_plan_uses_last_returned_inspection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory = make_factory(db)
        effect = _reserved(factory)
        claim = _claim(factory, effect.effect_id, run_id=effect.run_id)
        request = SinkEffectAttemptRequest(
            effect.effect_id, None, claim.generation, SinkEffectAttemptAction.INSPECT, CallType.FILESYSTEM, "a" * 64
        )
        for day in (2, 1):
            clock = datetime(2026, 1, day, tzinfo=UTC)
            monkeypatch.setattr(sink_effect_lifecycle, "now", lambda clock=clock: clock)
            attempt = _begin(factory, effect, request)
            _return(factory, effect, attempt, SinkEffectInspection(SinkEffectInspectionMode.INSPECTED, "target", {}))
        plan = replace(_plan(effect.effect_id), inspection_mode=SinkEffectInspectionMode.INSPECTED)
        bound = factory.execution.sink_effects.complete_plan(
            effect.effect_id, plan, claim=claim, coordination_token=leader_coordination_token(factory, effect.run_id)
        )
        assert bound.inspection_attempt_id == attempt.attempt_id


def test_deferred_send_and_late_settlement_keep_the_intent_number(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory = make_factory(db)
        effect, _, lease = _prepared(factory, count=1)
        token = leader_coordination_token(factory, effect.run_id)
        effects = factory.execution.sink_effects
        intent = _begin(factory, effect, replace(_request(effect, lease), call_kind=CallType.HTTP))
        _begin(factory, effect, _request(effect, lease, body="d"))
        sent = effects.begin_attempt(intent, coordination_token=token)
        result = SinkEffectAttemptResult(
            attempt_id=sent.attempt_id, evidence=encode_sink_effect_returned_result(_commit_result()), latency_ms=1.0, member_scoped=True
        )
        late = effects.record_attempt_result(result, coordination_token=token, late_return=sent)
        lost = effects.mark_response_lost(sent.attempt_id, coordination_token=token, recovery_lease=lease)
        assert intent.attempt_ordinal == sent.attempt_ordinal == late.attempt_ordinal == lost.attempt_ordinal == 0
        assert [a.attempt_ordinal for a in effects.get_attempts(effect.effect_id)] == [0, 1]


def check_competition(db: LandscapeDB, peer: LandscapeDB) -> None:
    factory = make_factory(db)
    effect, _, lease = _prepared(factory)
    token = leader_coordination_token(factory, effect.run_id)
    repositories = (factory.execution.sink_effects, make_factory(peer).execution.sink_effects)
    ready = Barrier(2)

    def begin(member: int):
        ready.wait()
        return repositories[member].begin_attempt(_request(effect, lease, member=member), coordination_token=token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(begin, (0, 1)))
    assert sorted(a.attempt_ordinal for a in attempts) == [0, 1]
    assert {a.attempt_id for a in repositories[0].get_attempts(effect.effect_id)} == {a.attempt_id for a in attempts}


def test_competing_sqlite_writers(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB.from_url(url) as db, LandscapeDB.from_url(url) as peer:
        check_competition(db, peer)


@pytest.mark.slow
def test_one_lookup_for_each_of_64000_repeated_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory = make_factory(db)
        effect = _reserved(factory)
        token = leader_coordination_token(factory, effect.run_id)
        request = SinkEffectAttemptRequest(
            effect.effect_id, None, effect.generation, SinkEffectAttemptAction.INSPECT, CallType.FILESYSTEM, "a" * 64
        )
        evidence = encode_sink_effect_returned_result(SinkEffectInspection(SinkEffectInspectionMode.INSPECTED, "target", {}))
        allocate = sink_effect_lifecycle._open_or_next_attempt_on
        lookups = 0
        statements = 0
        allocating = False

        @event.listens_for(db.engine, "before_cursor_execute")
        def count(*_args):
            nonlocal lookups, statements
            statements += 1
            if allocating:
                lookups += 1

        def measured(conn, request):
            nonlocal allocating
            allocating = True
            try:
                return allocate(conn, request)
            finally:
                allocating = False

        monkeypatch.setattr(sink_effect_lifecycle, "_open_or_next_attempt_on", measured)
        effects = factory.execution.sink_effects
        for number in range(64_000):
            statements = 0
            attempt = effects.begin_attempt(request, coordination_token=token)
            if number == 0:
                first_begin = statements
            assert statements == first_begin
            assert lookups == number + 1
            effects.record_attempt_result(
                SinkEffectAttemptResult(
                    attempt_id=attempt.attempt_id,
                    evidence=evidence,
                    latency_ms=1.0,
                    member_scoped=False,
                    effect_member_ordinals=frozenset({0}),
                ),
                coordination_token=token,
            )
        assert attempt.attempt_ordinal == 63_999
