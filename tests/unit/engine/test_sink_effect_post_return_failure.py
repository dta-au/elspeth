"""A failure after the provider returned leaves an honest attempt record.

The external effect has already happened when the provider returns. If
anything fails before its result is durably recorded, the attempt must read
``response_lost`` (outcome unknown, reconcile next), never stay at ``intent``
(which claims no call was made).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from elspeth.contracts.sink_effects import (
    SINK_EFFECT_COMMIT_RESULT_SCHEMA,
    SinkEffectAttemptResult,
    SinkEffectCommitResult,
    SinkEffectInspection,
    SinkEffectReconcileResult,
)
from elspeth.core.landscape.execution.sink_effect_attempt_results import SinkEffectReturnedResult
from elspeth.engine.executors import sink_effects as sink_effects_module
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import (
    _CumulativeObservableSink,
    _CumulativeTarget,
    _execution_request,
    _ResultDerivedReconciledSink,
)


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
        assert refused[0].evidence_json == '{"classification":"response_lost"}'
    finally:
        db.close()
