"""A failure after the provider returned leaves an honest attempt record.

The external effect has already happened when the provider returns. If
anything fails before its result is durably recorded, the attempt must read
``response_lost`` (outcome unknown, reconcile next), never stay at ``intent``
(which claims no call was made).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

import pytest
import rfc8785
from sqlalchemy import select

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_COMMIT_RESULT_SCHEMA,
    SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1,
    RestrictedSinkEffectContext,
    SinkEffectAttemptResult,
    SinkEffectCommitResult,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectReconcileResult,
    SinkEffectResponseLostCause,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import SinkEffectReturnedResult
from elspeth.core.landscape.execution.sink_effect_lifecycle import RESULT_REFUSAL_TYPE_NAMES, response_lost_evidence
from elspeth.core.landscape.schema import calls_table
from elspeth.engine.executors import sink_effects as sink_effects_module
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.stores import MockPayloadStore
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import (
    _CumulativeObservableSink,
    _CumulativeTarget,
    _execution_request,
    _ResultDerivedReconciledSink,
)
from tests.unit.engine.test_sink_effect_returned_record_bound import _OversizedMemberSink


def test_failure_after_the_provider_returned_records_the_commit_as_response_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def fail_after_commit_returned(result: SinkEffectReturnedResult) -> Mapping[str, object]:
        if type(result) is SinkEffectCommitResult:
            raise RuntimeError("injected failure after the provider returned")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        # raising=True: the patch fails unless the executor module exposes this name, so the failure is always injected.
        monkeypatch.setattr(sink_effects_module, "encode_sink_effect_returned_result", fail_after_commit_returned, raising=True)

        with pytest.raises(RuntimeError, match="injected failure after the provider returned"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), _CumulativeObservableSink(target)
            )

        assert target.published_rows == [[{"ordinal": 0}]]
        commit_states = [
            attempt.state.value
            for attempt in make_factory(db).execution.sink_effects.get_attempts_for_run(run_id)
            if attempt.action.value == "commit"
        ]
        assert commit_states == ["response_lost"]
    finally:
        db.close()


@pytest.mark.parametrize(
    ("action", "result_type", "sink_type"),
    [
        ("inspect", SinkEffectInspection, _CumulativeObservableSink),
        ("reconcile", SinkEffectReconcileResult, _ResultDerivedReconciledSink),
    ],
)
def test_result_construction_failure_marks_attempt_response_lost(
    monkeypatch: pytest.MonkeyPatch, action: str, result_type: type[SinkEffectReturnedResult], sink_type: type[_CumulativeObservableSink]
) -> None:
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def fail_after_return(result: SinkEffectReturnedResult) -> Mapping[str, object]:
        if type(result) is result_type:
            raise RuntimeError("injected result construction failure")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        sink = sink_type(_CumulativeTarget())
        monkeypatch.setattr(sink_effects_module, "encode_sink_effect_returned_result", fail_after_return, raising=True)

        with pytest.raises(RuntimeError, match="injected result construction failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )

        matching = [
            attempt.state.value
            for attempt in make_factory(db).execution.sink_effects.get_attempts_for_run(run_id)
            if attempt.action.value == action
        ]
        assert matching == ["response_lost"]
        if action == "inspect":
            assert sink.inspect_calls == 1
        else:
            assert sink.reconcile_calls == 1
    finally:
        db.close()


def refusing_attempt_record(*, member_scoped: bool, schema: str) -> Any:
    """``SinkEffectAttemptResult``, refusing to construct the one record named by scope and envelope schema."""
    real_attempt_result = SinkEffectAttemptResult

    def construct(**kwargs: Any) -> SinkEffectAttemptResult:
        if kwargs["member_scoped"] is member_scoped and kwargs["evidence"]["schema"] == schema:
            raise ValueError("injected attempt record refusal")
        return real_attempt_result(**kwargs)

    return construct


@pytest.mark.parametrize(
    ("action", "schema"),
    [
        pytest.param("inspect", "sink-effect-inspection-result-v1", id="inspect"),
        pytest.param("commit", SINK_EFFECT_COMMIT_RESULT_SCHEMA, id="commit"),
    ],
)
def test_a_refused_attempt_record_marks_the_attempt_response_lost(monkeypatch: pytest.MonkeyPatch, action: str, schema: str) -> None:
    """The attempt record's own construction refuses, after the provider returned."""
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        monkeypatch.setattr(
            sink_effects_module, "SinkEffectAttemptResult", refusing_attempt_record(member_scoped=False, schema=schema), raising=True
        )

        with pytest.raises(ValueError, match="injected attempt record refusal"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), _CumulativeObservableSink(_CumulativeTarget())
            )

        refused = [
            attempt for attempt in make_factory(db).execution.sink_effects.get_attempts_for_run(run_id) if attempt.action.value == action
        ]
        assert [attempt.state.value for attempt in refused] == ["response_lost"]
        assert refused[0].evidence_json == refused_bytes("ValueError")
    finally:
        db.close()


# --- Why the attempt is response_lost: the call lost its answer, or the executor refused the answer it held ---

UNRECORDED_BYTES = '{"classification":"response_lost"}'


def refused_bytes(refusal_type: str) -> str:
    return '{"cause":"result_refused","classification":"response_lost","refusal_type":"' + refusal_type + '"}'


def _attempts(db: Any, run_id: str, action: str, *, member_ordinal: int | None = None) -> list[Any]:
    return [
        attempt
        for attempt in make_factory(db).execution.sink_effects.get_attempts_for_run(run_id)
        if attempt.action.value == action and attempt.member_ordinal == member_ordinal
    ]


def _error_call_payloads(db: Any) -> list[str]:
    with db.engine.connect() as conn:
        return [row.error_json for row in conn.execute(select(calls_table.c.error_json).where(calls_table.c.status == "error"))]


def test_the_unrecorded_payload_is_byte_identical_to_earlier_releases() -> None:
    evidence = response_lost_evidence(SinkEffectResponseLostCause.UNRECORDED, None)
    assert canonical_json(evidence) == UNRECORDED_BYTES
    assert (
        hashlib.sha256(canonical_json(evidence).encode("utf-8")).hexdigest() == hashlib.sha256(UNRECORDED_BYTES.encode("utf-8")).hexdigest()
    )


@pytest.mark.parametrize("name", sorted(RESULT_REFUSAL_TYPE_NAMES))
def test_the_refused_payload_names_only_the_exception_type(name: str) -> None:
    evidence = response_lost_evidence(SinkEffectResponseLostCause.RESULT_REFUSED, name)
    assert canonical_json(evidence) == refused_bytes(name)


def test_the_recorded_refusal_names_are_exactly_the_named_refusal_types() -> None:
    """The executor's named types and the lifecycle's closed names are one set, each a caught refusal type."""
    named = sink_effects_module._NAMED_RESULT_REFUSALS
    assert {refusal.__name__ for refusal in named} == RESULT_REFUSAL_TYPE_NAMES
    assert all(issubclass(refusal, sink_effects_module._RETURNED_RESULT_REFUSALS) for refusal in named)
    # The isinstance fallback is order-free only while the two refusal bases are disjoint.
    assert not issubclass(LandscapeRecordError, ValueError)
    assert not issubclass(ValueError, LandscapeRecordError)


@pytest.mark.parametrize(
    ("cause", "refusal_type", "error"),
    [
        pytest.param(SinkEffectResponseLostCause.UNRECORDED, "ValueError", ValueError, id="unrecorded-with-type"),
        pytest.param(SinkEffectResponseLostCause.RESULT_REFUSED, None, ValueError, id="refused-without-type"),
        pytest.param(SinkEffectResponseLostCause.RESULT_REFUSED, "evidence exceeds 64 KiB", ValueError, id="refused-with-message"),
        pytest.param(SinkEffectResponseLostCause.RESULT_REFUSED, "PluginNamedRefusal", ValueError, id="refused-with-open-name"),
        pytest.param("result_refused", "ValueError", TypeError, id="cause-not-enum"),
    ],
)
def test_response_lost_evidence_refuses_an_inconsistent_cause(cause: Any, refusal_type: str | None, error: type[Exception]) -> None:
    with pytest.raises(error):
        response_lost_evidence(cause, refusal_type)


# The calls raise ValueError, a type the post-return validation also raises
# (as a sink's own result constructor does inside its call): only where the
# raise happens may decide the cause, never its type.
class _RaisingCommitSink(_CumulativeObservableSink):
    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        self.commit_calls += 1
        raise ValueError("injected provider failure")


class _RaisingInspectSink(_CumulativeObservableSink):
    def inspect_effect(self, request: SinkEffectInspectionRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectInspection:
        self.inspect_calls += 1
        raise ValueError("injected provider failure")


class _RaisingReconcileSink(_ResultDerivedReconciledSink):
    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        self.reconcile_calls += 1
        raise ValueError("injected provider failure")


@pytest.mark.parametrize(
    ("action", "sink_type"),
    [
        pytest.param("commit", _RaisingCommitSink, id="commit"),
        pytest.param("inspect", _RaisingInspectSink, id="inspect"),
        pytest.param("reconcile", _RaisingReconcileSink, id="reconcile"),
    ],
)
def test_a_raising_provider_call_stays_unrecorded(action: str, sink_type: type[_CumulativeObservableSink]) -> None:
    """The call itself raised: no answer was held, so the cause is not recorded."""
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        with pytest.raises(ValueError, match="injected provider failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink_type(_CumulativeTarget())
            )
        (attempt,) = _attempts(db, run_id, action)
        assert attempt.state.value == "response_lost"
        assert attempt.evidence_json == UNRECORDED_BYTES
        assert UNRECORDED_BYTES in _error_call_payloads(db)
    finally:
        db.close()


class _ArmsHeartbeatFailureOnCommit(_CumulativeObservableSink):
    """Publishes, then arms one heartbeat failure for the check that follows its call."""

    def __init__(self, target: _CumulativeTarget) -> None:
        super().__init__(target)
        self.armed = False

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        result = super().commit_effect(plan, ctx)
        self.armed = True
        return result


def test_a_failed_heartbeat_after_the_call_stays_unrecorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heartbeat raises LandscapeRecordError, a refusal type: its place before the post-return handler keeps it unrecorded."""
    sink = _ArmsHeartbeatFailureOnCommit(_CumulativeTarget())
    real_refresh = sink_effects_module._SinkEffectLeaseHeartbeat.refresh_and_check

    def refresh_and_check(self: Any, *, coordination_token: Any) -> None:
        if sink.armed:
            sink.armed = False
            raise LandscapeRecordError("injected heartbeat failure")
        real_refresh(self, coordination_token=coordination_token)

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        monkeypatch.setattr(sink_effects_module._SinkEffectLeaseHeartbeat, "refresh_and_check", refresh_and_check, raising=True)
        with pytest.raises(LandscapeRecordError, match="injected heartbeat failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )
        assert sink.commit_calls == 1
        (attempt,) = _attempts(db, run_id, "commit")
        assert attempt.state.value == "response_lost"
        assert attempt.evidence_json == UNRECORDED_BYTES
    finally:
        db.close()


class _PluginNamedRefusal(ValueError):
    """A ValueError subclass whose name is outside the closed set."""


class _PluginNamedRecordRefusal(LandscapeRecordError):
    """A LandscapeRecordError subclass with a name outside the closed set."""


@pytest.mark.parametrize(
    ("action", "result_type", "sink_type"),
    [
        pytest.param("commit", SinkEffectCommitResult, _CumulativeObservableSink, id="commit"),
        pytest.param("inspect", SinkEffectInspection, _CumulativeObservableSink, id="inspect"),
        pytest.param("reconcile", SinkEffectReconcileResult, _ResultDerivedReconciledSink, id="reconcile"),
    ],
)
@pytest.mark.parametrize(
    ("refusal", "recorded"),
    [
        pytest.param(ValueError, "ValueError", id="value-error"),
        pytest.param(rfc8785.IntegerDomainError, "IntegerDomainError", id="rfc8785-named"),
        pytest.param(_PluginNamedRefusal, "ValueError", id="open-value-error-subclass"),
        pytest.param(_PluginNamedRecordRefusal, "LandscapeRecordError", id="open-record-error-subclass"),
    ],
)
def test_a_refused_returned_result_records_its_cause(
    monkeypatch: pytest.MonkeyPatch,
    refusal: type[Exception],
    recorded: str,
    action: str,
    result_type: type[SinkEffectReturnedResult],
    sink_type: type[_CumulativeObservableSink],
) -> None:
    """The call returned and its result was refused: the row and its call say so, naming only a closed type name."""
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def refuse(result: SinkEffectReturnedResult) -> Mapping[str, object]:
        if type(result) is result_type:
            raise refusal("injected refusal carrying 'quoted-plugin-key' text")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        monkeypatch.setattr(sink_effects_module, "encode_sink_effect_returned_result", refuse, raising=True)
        with pytest.raises(refusal, match="injected refusal"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink_type(_CumulativeTarget())
            )
        (attempt,) = _attempts(db, run_id, action)
        assert attempt.state.value == "response_lost"
        assert attempt.evidence_json == refused_bytes(recorded)
        payloads = _error_call_payloads(db)
        assert refused_bytes(recorded) in payloads
        assert not any("quoted-plugin-key" in payload for payload in payloads)
    finally:
        db.close()


@pytest.mark.parametrize(
    ("action", "result_type", "sink_type", "member_ordinal"),
    [
        pytest.param("commit", SinkEffectCommitResult, _CumulativeObservableSink, None, id="commit"),
        pytest.param("inspect", SinkEffectInspection, _CumulativeObservableSink, None, id="inspect"),
        pytest.param("reconcile", SinkEffectReconcileResult, _ResultDerivedReconciledSink, None, id="reconcile"),
        pytest.param("commit", SinkEffectCommitResult, _OversizedMemberSink, 0, id="member-commit"),
    ],
)
@pytest.mark.parametrize("defect", [RuntimeError, TypeError], ids=["runtime-error", "type-error"])
def test_a_defect_after_the_return_is_not_recorded_as_a_refused_result(
    monkeypatch: pytest.MonkeyPatch,
    defect: type[Exception],
    action: str,
    result_type: type[SinkEffectReturnedResult],
    sink_type: type[_CumulativeObservableSink],
    member_ordinal: int | None,
) -> None:
    """Only the validation's own refusal types name a cause; any other error, TypeError included, stays unrecorded."""
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def fail(result: SinkEffectReturnedResult) -> Mapping[str, object]:
        if type(result) is result_type:
            raise defect("injected defect after the provider returned")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 1)
        sink = _OversizedMemberSink() if sink_type is _OversizedMemberSink else sink_type(_CumulativeTarget())
        monkeypatch.setattr(sink_effects_module, "encode_sink_effect_returned_result", fail, raising=True)
        with pytest.raises(defect, match="injected defect after the provider returned"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )
        lost = [
            attempt.evidence_json
            for attempt in _attempts(db, run_id, action, member_ordinal=member_ordinal)
            if attempt.state.value == "response_lost"
        ]
        assert lost == [UNRECORDED_BYTES]
    finally:
        db.close()


class _PrecomputedReconcileCarryingOrdinals(_CumulativeObservableSink):
    """A precomputed sink whose reconcile wrongly claims result-derived ordinals once its effect is applied."""

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        self.reconcile_calls += 1
        if self._target.effect_id != plan.effect_id:
            return SinkEffectReconcileResult.not_applied(evidence={"target": "not_applied"})
        assert self._target.descriptor is not None
        return SinkEffectReconcileResult.applied(
            self._target.descriptor, evidence={"effect_id": plan.effect_id}, accepted_ordinals=(0,), diverted_ordinals=()
        )


def _lose_commit_response(seam: SinkEffectExecutionSeam) -> None:
    if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
        raise SinkEffectInjectedFault(seam)


def test_a_lost_commit_stays_unrecorded_and_a_refused_precomputed_reconcile_records_its_cause() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        sink = _PrecomputedReconcileCarryingOrdinals(_CumulativeTarget())
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=_lose_commit_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, sink)
        (commit,) = _attempts(db, run_id, "commit")
        assert commit.evidence_json == UNRECORDED_BYTES

        with pytest.raises(LandscapeRecordError, match="precomputed reconciliation must not carry result-derived ordinals"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                request, sink
            )
        # The first run reconciled once before committing (returned, not applied);
        # the resume's reconcile is the refused one.
        lost = [attempt.evidence_json for attempt in _attempts(db, run_id, "reconcile") if attempt.state.value == "response_lost"]
        assert lost == [refused_bytes("LandscapeRecordError")]
    finally:
        db.close()


def test_member_sites_record_both_causes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Member commit lost at its seam stays unrecorded; the member reconcile result refused on resume names its cause."""
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 2)
        sink = _OversizedMemberSink()
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=_lose_commit_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, sink)
        (member_commit,) = _attempts(db, run_id, "commit", member_ordinal=0)
        assert member_commit.evidence_json == UNRECORDED_BYTES

        monkeypatch.setattr(
            sink_effects_module,
            "SinkEffectAttemptResult",
            refusing_attempt_record(member_scoped=True, schema=SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1),
            raising=True,
        )
        with pytest.raises(ValueError, match="injected attempt record refusal"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                request, sink
            )
        lost = [
            attempt.evidence_json
            for attempt in _attempts(db, run_id, "reconcile", member_ordinal=0)
            if attempt.state.value == "response_lost"
        ]
        assert lost == [refused_bytes("ValueError")]
    finally:
        db.close()


def test_a_refused_member_commit_result_records_its_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 2)
        monkeypatch.setattr(
            sink_effects_module,
            "SinkEffectAttemptResult",
            refusing_attempt_record(member_scoped=True, schema=SINK_EFFECT_COMMIT_RESULT_SCHEMA),
            raising=True,
        )
        with pytest.raises(ValueError, match="injected attempt record refusal"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), _OversizedMemberSink()
            )
        (member_commit,) = _attempts(db, run_id, "commit", member_ordinal=0)
        assert member_commit.state.value == "response_lost"
        assert member_commit.evidence_json == refused_bytes("ValueError")
    finally:
        db.close()


class _RaisingMemberCommitSink(_OversizedMemberSink):
    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        del plan, member, effect_input, ctx
        self.external_calls += 1
        raise ValueError("injected provider failure")


class _RaisingMemberReconcileSink(_OversizedMemberSink):
    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult:
        del plan, member, effect_input, ctx
        raise ValueError("injected provider failure")


def test_a_raising_member_commit_call_stays_unrecorded() -> None:
    """A refusal-typed raise from the member CALL holds no answer, so its attempt stays unrecorded."""
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 2)
        sink = _RaisingMemberCommitSink()
        with pytest.raises(ValueError, match="injected provider failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )
        assert sink.external_calls == 1
        (member_commit,) = _attempts(db, run_id, "commit", member_ordinal=0)
        assert member_commit.state.value == "response_lost"
        assert member_commit.evidence_json == UNRECORDED_BYTES
        assert UNRECORDED_BYTES in _error_call_payloads(db)
    finally:
        db.close()


def test_a_raising_member_reconcile_call_stays_unrecorded() -> None:
    """After a lost member commit, a refusal-typed raise from the member reconcile CALL stays unrecorded too."""
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 2)
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=_lose_commit_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, _OversizedMemberSink())
        with pytest.raises(ValueError, match="injected provider failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                request, _RaisingMemberReconcileSink()
            )
        lost = [
            attempt.evidence_json
            for attempt in _attempts(db, run_id, "reconcile", member_ordinal=0)
            if attempt.state.value == "response_lost"
        ]
        assert lost == [UNRECORDED_BYTES]
    finally:
        db.close()


def test_a_refused_reconcile_is_read_back_by_the_next_reconcile_to_finalization(monkeypatch: pytest.MonkeyPatch) -> None:
    """A RESULT_REFUSED row is read back, not only recorded: the next pass reconciles past it and finalizes once."""
    encode_returned_result = sink_effects_module.encode_sink_effect_returned_result

    def refuse(result: SinkEffectReturnedResult) -> Mapping[str, object]:
        if type(result) is SinkEffectReconcileResult:
            raise ValueError("injected reconcile refusal")
        return encode_returned_result(result)

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory, worker_id="worker-a", fault_hook=_lose_commit_response, coordination_token=leader_token_for(db, run_id)
            ).execute(request, _CumulativeObservableSink(target))
        with monkeypatch.context() as patch:
            patch.setattr(sink_effects_module, "encode_sink_effect_returned_result", refuse, raising=True)
            with pytest.raises(ValueError, match="injected reconcile refusal"):
                SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                    request, _CumulativeObservableSink(target)
                )
        refused = [attempt for attempt in _attempts(db, run_id, "reconcile") if attempt.state.value == "response_lost"]
        assert [attempt.evidence_json for attempt in refused] == [refused_bytes("ValueError")]

        final_sink = _CumulativeObservableSink(target)
        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, final_sink
        )
        assert result.effect.state.value == "finalized"
        assert final_sink.commit_calls == 0
        assert target.published_rows == [[{"ordinal": 0}]]
        states = [attempt.state.value for attempt in _attempts(db, run_id, "reconcile")]
        assert states.count("response_lost") == 1
        assert states.count("returned") >= 1
    finally:
        db.close()
