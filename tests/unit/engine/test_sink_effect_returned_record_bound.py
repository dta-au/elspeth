"""An effect-level returned record over many rows is recorded, so the effect finalizes.

The engine records each provider return with the partition it validated. For
an effect-level commit or reconcile, that partition grows with the rows in the
effect and is checked by finalization against the request partition, so it is
not a reason to refuse the record. These tests run the database sink, whose
returned record carries the partition at the top level and again inside its
own evidence, at sizes where the full envelope exceeds 64 KiB.

The second test is the unit form of resuming a stuck run: the write landed,
its response was lost, and the next attempt reconciles from the ledger marker.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, func, select

from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    MemberSinkEffectCapability,
    RestrictedSinkEffectContext,
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectCommitResult,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectReconcileResult,
    SinkEffectState,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.stores import MockPayloadStore
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import (
    _CumulativeObservableSink,
    _CumulativeTarget,
    _execution_request,
    _ResultDerivedReconciledSink,
)

LEDGER_TABLE = "_elspeth_sink_effects"

# 1,000 rows is below every limit. At 7,000 and 10,000 rows the returned
# envelope exceeds 64 KiB only with its top-level ordinal lists included; the
# effect-level record exempts those lists, so these effects finalize.
_SIZES = [1_000, 7_000, 10_000]


def provision_database(url: str) -> None:
    engine = create_engine(url)
    metadata = MetaData()
    Table("output", metadata, Column("ordinal", Integer, nullable=False))
    database_effect_ledger_table(metadata, LEDGER_TABLE)
    metadata.create_all(engine)
    engine.dispose()


def database_counts(url: str) -> tuple[int, int, int]:
    """(rows, distinct ordinals, ledger markers) in the target database."""
    engine = create_engine(url)
    metadata = MetaData()
    output = Table("output", metadata, autoload_with=engine)
    ledger = Table(LEDGER_TABLE, metadata, autoload_with=engine)
    with engine.connect() as conn:
        rows = conn.scalar(select(func.count()).select_from(output))
        distinct = conn.scalar(select(func.count(func.distinct(output.c.ordinal))))
        markers = conn.scalar(select(func.count()).select_from(ledger))
    engine.dispose()
    assert type(rows) is int and type(distinct) is int and type(markers) is int
    return rows, distinct, markers


def database_sink(url: str) -> DatabaseSink:
    return inject_write_failure(
        DatabaseSink(
            {
                "url": url,
                "table": "output",
                "schema": {"mode": "fixed", "fields": ["ordinal: int"]},
                "if_exists": "append",
                "effect_ledger": {"table": LEDGER_TABLE, "schema_version": 1, "permissions": ["select", "insert"]},
            }
        )
    )


@pytest.mark.parametrize("rows", _SIZES)
def test_database_effect_over_many_rows_publishes_once_and_finalizes(tmp_path: Path, rows: int) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, rows)

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members), database_sink(url)
        )

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (rows, rows, 1)
        assert {member.member_state for member in factory.execution.sink_effects.get_members(result.effect.effect_id)} == {"finalized"}
    finally:
        db.close()


@pytest.mark.parametrize("rows", _SIZES)
def test_lost_database_commit_over_many_rows_reconciles_without_republishing(tmp_path: Path, rows: int) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, rows)
        request = _execution_request(run_id, sink_id, members)

        def lose_the_response(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=lose_the_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, database_sink(url))
        assert database_counts(url) == (rows, rows, 1)

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, database_sink(url)
        )

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (rows, rows, 1)
    finally:
        db.close()


def _nested(depth: int) -> dict[str, object]:
    """``depth`` nested mappings."""
    value: object = 1
    for _ in range(depth):
        value = {"k": value}
    assert type(value) is dict
    return value


@pytest.mark.parametrize(
    ("extra_metadata", "message"),
    [
        # Control: the database sink copies its descriptor into its own
        # evidence, so the evidence check refuses a credential-shaped
        # descriptor, and did so before the record check existed. It shows the
        # rollback, not the record check.
        pytest.param(
            {"note": "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20},
            "evidence must be credential-free",
            id="control-evidence-check-predates-record-check",
        ),
        # The record holds that evidence one level deeper than the evidence
        # check sees it, so only the record check refuses this one.
        pytest.param({"deep": _nested(29)}, "commit result record must be credential-free", id="record-deeper-than-evidence"),
    ],
)
def test_a_commit_result_refused_at_construction_leaves_nothing_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_metadata: dict[str, object], message: str
) -> None:
    """The database sink builds its result inside its write transaction, after its inserts.

    A descriptor that fails the attempt record's evidence check is refused by
    the result constructor, so the transaction rolls back the rows and the
    ledger marker. Were it refused only when the engine records the attempt,
    the rows and marker would already be committed.
    """
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    real_for_database = ArtifactDescriptor.for_database
    built: list[ArtifactDescriptor] = []

    def extended_for_database(**kwargs: Any) -> ArtifactDescriptor:
        descriptor = real_for_database(**kwargs)
        assert descriptor.metadata is not None
        extended = replace(descriptor, metadata=MappingProxyType({**descriptor.metadata, **extra_metadata}))
        built.append(extended)
        return extended

    monkeypatch.setattr(ArtifactDescriptor, "for_database", staticmethod(extended_for_database))
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 3)

        with pytest.raises(ValueError, match=message):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), database_sink(url)
            )

        # Only the sink's commit built a descriptor, and its inserts rolled back.
        assert len(built) == 1
        assert database_counts(url) == (0, 0, 0)
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert effect.state is SinkEffectState.IN_FLIGHT
        attempts = factory.execution.sink_effects.get_attempts(effect.effect_id)
        commits = [attempt for attempt in attempts if attempt.action is SinkEffectAttemptAction.COMMIT]
        assert len(commits) == 1
        # The engine cannot tell a raising commit from a lost response, so it
        # records the classification only; no returned result is stored.
        assert commits[0].state is SinkEffectAttemptState.RESPONSE_LOST
        assert commits[0].evidence_json == '{"classification":"response_lost"}'
    finally:
        db.close()


def test_database_effect_attempt_storage_grows_linearly(tmp_path: Path) -> None:
    totals: list[int] = []
    for rows in (2_000, 8_000):
        url = f"sqlite:///{tmp_path / f'target-{rows}.db'}"
        provision_database(url)
        db = make_landscape_db()
        try:
            factory = make_factory(db, payload_store=MockPayloadStore())
            run_id, sink_id, members = _pipeline_members(factory, rows)
            result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), database_sink(url)
            )
            assert result.effect.state.value == "finalized"
            total = sum(
                len(attempt.evidence_json.encode("utf-8"))
                for attempt in factory.execution.sink_effects.get_attempts(result.effect.effect_id)
                if attempt.evidence_json is not None
            )
            print(f"stored attempt evidence bytes for {rows} rows: {total}")
            totals.append(total)
        finally:
            db.close()
    assert totals[1] / totals[0] <= 4.5


class _OversizedMemberSink(_CumulativeObservableSink, MemberSinkEffectCapability):
    def __init__(self) -> None:
        super().__init__(_CumulativeTarget())
        self.external_calls = 0

    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        del plan, member, effect_input, ctx
        return SinkEffectReconcileResult.not_applied(evidence={"status": "not_applied"})

    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        del member, ctx
        self.external_calls += 1
        assert plan.expected_descriptor is not None
        return SinkEffectCommitResult(
            descriptor=plan.expected_descriptor,
            evidence={},
            accepted_ordinals=tuple(item.ordinal for item in effect_input.members),
            diverted_ordinals=(),
        )


def test_oversized_member_record_ends_response_lost() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 13_000)
        sink = _OversizedMemberSink()
        with pytest.raises(ValueError, match="member-scoped evidence canonical JSON exceeds the 64 KiB limit"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        attempts = factory.execution.sink_effects.get_attempts(effect.effect_id)
        member_commits = [attempt for attempt in attempts if attempt.member_ordinal == 0 and attempt.action.value == "commit"]
        assert len(member_commits) == 1
        assert member_commits[0].state.value == "response_lost"
        assert effect.state.value != "finalized"
        assert sink.external_calls == 1
        assert all(
            len(attempt.evidence_json.encode("utf-8")) <= 65_536
            for attempt in attempts
            if attempt.member_ordinal is not None and attempt.evidence_json is not None
        )
    finally:
        db.close()


# An effect-level partition is exempt from the 64 KiB bound only because it
# must name distinct members of the effect. A provider claiming ordinals beyond
# them is refused before anything is stored, inside the attempt's response-loss
# handler, so the attempt ends response_lost and the effect is not finalized.
_OVERCLAIM = tuple(range(20_000))


class _ClaimingCommitSink(_CumulativeObservableSink):
    def __init__(self, claimed: tuple[int, ...]) -> None:
        super().__init__(_CumulativeTarget())
        self._claimed = claimed

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        published = super().commit_effect(plan, ctx)
        return SinkEffectCommitResult(descriptor=published.descriptor, evidence={}, accepted_ordinals=self._claimed, diverted_ordinals=())


class _ClaimingPrecomputedReconcileSink(_CumulativeObservableSink):
    def __init__(self, claimed: tuple[int, ...]) -> None:
        super().__init__(_CumulativeTarget())
        self._claimed = claimed

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        self.reconcile_calls += 1
        assert plan.expected_descriptor is not None
        return SinkEffectReconcileResult.applied(
            plan.expected_descriptor, evidence={}, accepted_ordinals=self._claimed, diverted_ordinals=()
        )


class _ClaimingResultDerivedReconcileSink(_ResultDerivedReconciledSink):
    def __init__(self, claimed: tuple[int, ...]) -> None:
        super().__init__(_CumulativeTarget())
        self._claimed = claimed

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del plan, ctx
        self.reconcile_calls += 1
        assert self._target.descriptor is not None
        return SinkEffectReconcileResult.applied(
            self._target.descriptor, evidence={}, accepted_ordinals=self._claimed, diverted_ordinals=()
        )


@pytest.mark.parametrize(
    ("sink_type", "claimed", "action", "commits", "message"),
    [
        pytest.param(_ClaimingCommitSink, _OVERCLAIM, "commit", 1, "outside the effect's members", id="commit-20000"),
        pytest.param(
            _ClaimingPrecomputedReconcileSink,
            _OVERCLAIM,
            "reconcile",
            0,
            "precomputed reconciliation must not carry result-derived ordinals",
            id="precomputed-reconcile-20000",
        ),
        pytest.param(
            _ClaimingPrecomputedReconcileSink,
            (0,),
            "reconcile",
            0,
            "precomputed reconciliation must not carry result-derived ordinals",
            id="precomputed-reconcile-member-ordinal",
        ),
        pytest.param(
            _ClaimingResultDerivedReconcileSink,
            _OVERCLAIM,
            "reconcile",
            0,
            "outside the effect's members",
            id="result-derived-reconcile-20000",
        ),
        pytest.param(_ClaimingCommitSink, (2**53,), "commit", 1, "outside the effect's members", id="commit-unsafe-integer"),
    ],
)
def test_effect_level_partition_beyond_the_effect_members_ends_response_lost(
    sink_type: type[_ClaimingCommitSink | _ClaimingPrecomputedReconcileSink | _ClaimingResultDerivedReconcileSink],
    claimed: tuple[int, ...],
    action: str,
    commits: int,
    message: str,
) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 1)
        sink = sink_type(claimed)
        with pytest.raises((ValueError, LandscapeRecordError)) as refused:
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )
        (effect,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        attempts = factory.execution.sink_effects.get_attempts(effect.effect_id)
        refused_attempts = [attempt for attempt in attempts if attempt.action.value == action]
        assert len(refused_attempts) == 1
        assert refused_attempts[0].state.value == "response_lost"
        # The provider answered and the executor refused the answer: the record
        # names that cause and the refusing type, never the claim itself.
        assert refused_attempts[0].evidence_json == (
            '{"cause":"result_refused","classification":"response_lost","refusal_type":"' + type(refused.value).__name__ + '"}'
        )
        assert all(len(attempt.evidence_json.encode("utf-8")) <= 65_536 for attempt in attempts if attempt.evidence_json is not None)
        assert effect.state.value != "finalized"
        assert sink.commit_calls == commits
        assert message in str(refused.value)
    finally:
        db.close()
