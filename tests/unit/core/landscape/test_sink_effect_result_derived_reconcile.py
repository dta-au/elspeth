"""Closed carrier proofs for result-derived sink reconciliation."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectCommitResult,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectReconcileResult,
)
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import (
    decode_sink_effect_returned_result,
    encode_sink_effect_returned_result,
)

_DESCRIPTOR = ArtifactDescriptor(
    artifact_type="database",
    path_or_uri="database-result:sha256:" + "a" * 64,
    content_hash="b" * 64,
    size_bytes=2,
    metadata=MappingProxyType({"table": "output", "row_count": 0}),
)

_INSPECTION = SinkEffectInspection(
    mode=SinkEffectInspectionMode.INSPECTED,
    reference="output.csv",
    evidence={"marker": "inspect"},
)
_COMMIT = SinkEffectCommitResult(
    descriptor=_DESCRIPTOR,
    evidence={"marker": "commit"},
    accepted_ordinals=(0,),
    diverted_ordinals=(),
)
_RECONCILE = SinkEffectReconcileResult.applied(
    _DESCRIPTOR,
    evidence={"marker": "reconcile"},
    accepted_ordinals=(0,),
    diverted_ordinals=(),
)


def test_reconcile_carrier_round_trips_exact_result_partition() -> None:
    result = SinkEffectReconcileResult.applied(
        _DESCRIPTOR,
        evidence={"marker": "exact"},
        accepted_ordinals=(0, 2),
        diverted_ordinals=(1,),
    )

    encoded = encode_sink_effect_returned_result(result)
    decoded = decode_sink_effect_returned_result(SinkEffectAttemptAction.RECONCILE, canonical_json(encoded))

    assert decoded == result


def test_reconcile_carrier_rejects_partial_or_overlapping_partition() -> None:
    with pytest.raises(ValueError, match="both be present"):
        SinkEffectReconcileResult.applied(
            _DESCRIPTOR,
            evidence={},
            accepted_ordinals=(0,),
        )
    with pytest.raises(ValueError, match="must not overlap"):
        SinkEffectReconcileResult.applied(
            _DESCRIPTOR,
            evidence={},
            accepted_ordinals=(0,),
            diverted_ordinals=(0,),
        )


@pytest.mark.parametrize(
    ("action", "stored"),
    [
        (SinkEffectAttemptAction.INSPECT, _COMMIT),
        (SinkEffectAttemptAction.INSPECT, _RECONCILE),
        (SinkEffectAttemptAction.COMMIT, _INSPECTION),
        (SinkEffectAttemptAction.COMMIT, _RECONCILE),
        (SinkEffectAttemptAction.RECONCILE, _INSPECTION),
        (SinkEffectAttemptAction.RECONCILE, _COMMIT),
    ],
    ids=lambda v: v.value if isinstance(v, SinkEffectAttemptAction) else type(v).__name__,
)
def test_cross_action_envelope_is_refused_not_decoded_as_the_wrong_member(
    action: SinkEffectAttemptAction,
    stored: SinkEffectInspection | SinkEffectCommitResult | SinkEffectReconcileResult,
) -> None:
    """`_returned_attempt`'s @overload narrowing relies on this refusal: a durable
    row whose evidence carries another action's envelope must raise, never
    return a different union member than the action requested.
    """
    encoded = canonical_json(encode_sink_effect_returned_result(stored))

    with pytest.raises(LandscapeRecordError, match="envelope is divergent"):
        decode_sink_effect_returned_result(action, encoded)


@pytest.mark.parametrize(
    ("action", "stored"),
    [
        (SinkEffectAttemptAction.INSPECT, _INSPECTION),
        (SinkEffectAttemptAction.COMMIT, _COMMIT),
        (SinkEffectAttemptAction.RECONCILE, _RECONCILE),
    ],
    ids=lambda v: v.value if isinstance(v, SinkEffectAttemptAction) else type(v).__name__,
)
def test_matching_action_envelope_round_trips(
    action: SinkEffectAttemptAction,
    stored: SinkEffectInspection | SinkEffectCommitResult | SinkEffectReconcileResult,
) -> None:
    encoded = canonical_json(encode_sink_effect_returned_result(stored))

    assert decode_sink_effect_returned_result(action, encoded) == stored


# canonical_json writes an integral double in [2**53, 1e21) in integer notation
# (float(2**60) as 1152921504606847000). That literal is the double's shortest
# form, not its exact value: a plain json.loads reads back the int
# 1152921504606847000, which is a different number than 2**60 and an int the
# encoder itself refuses.
_BEYOND_SAFE_INTEGER = float(2**60)
_BEYOND_SAFE_INTEGER_LITERAL = "1152921504606847000"


@pytest.mark.parametrize(
    ("action", "stored"),
    [
        (
            SinkEffectAttemptAction.INSPECT,
            SinkEffectInspection(
                mode=SinkEffectInspectionMode.INSPECTED,
                reference="output.csv",
                evidence={"mean": _BEYOND_SAFE_INTEGER},
            ),
        ),
        (
            SinkEffectAttemptAction.COMMIT,
            SinkEffectCommitResult(
                descriptor=_DESCRIPTOR,
                evidence={"mean": _BEYOND_SAFE_INTEGER},
                accepted_ordinals=(0,),
                diverted_ordinals=(),
            ),
        ),
        (
            SinkEffectAttemptAction.COMMIT,
            SinkEffectCommitResult(
                descriptor=ArtifactDescriptor(
                    artifact_type="database",
                    path_or_uri="database-result:sha256:" + "a" * 64,
                    content_hash="b" * 64,
                    size_bytes=2,
                    metadata=MappingProxyType({"table": "output", "row_count": 0, "mean": _BEYOND_SAFE_INTEGER}),
                ),
                evidence={"marker": "commit"},
                accepted_ordinals=(0,),
                diverted_ordinals=(),
            ),
        ),
        (
            SinkEffectAttemptAction.RECONCILE,
            SinkEffectReconcileResult.applied(
                _DESCRIPTOR,
                evidence={"mean": -_BEYOND_SAFE_INTEGER},
                accepted_ordinals=(0,),
                diverted_ordinals=(),
            ),
        ),
    ],
    ids=["inspect-evidence", "commit-evidence", "commit-descriptor-metadata", "reconcile-evidence-negative"],
)
def test_a_double_beyond_the_safe_integer_range_round_trips_exactly(
    action: SinkEffectAttemptAction,
    stored: SinkEffectInspection | SinkEffectCommitResult | SinkEffectReconcileResult,
) -> None:
    encoded = canonical_json(encode_sink_effect_returned_result(stored))
    assert _BEYOND_SAFE_INTEGER_LITERAL in encoded

    assert decode_sink_effect_returned_result(action, encoded) == stored


def test_an_integer_literal_that_is_not_a_doubles_canonical_form_is_refused() -> None:
    # 9007199254740993 rounds to 2**53, whose canonical form is 9007199254740992,
    # so canonical_json never wrote this literal and it must not be read as a double.
    text = '{"evidence":{"n":9007199254740993},"mode":"inspected","reference":"output.csv","schema":"sink-effect-inspection-result-v1"}'

    with pytest.raises(LandscapeRecordError, match="invalid result JSON"):
        decode_sink_effect_returned_result(SinkEffectAttemptAction.INSPECT, text)


def test_a_safe_integer_still_decodes_as_an_int() -> None:
    stored = SinkEffectCommitResult(
        descriptor=_DESCRIPTOR,
        evidence={"count": 2**53 - 1},
        accepted_ordinals=(0,),
        diverted_ordinals=(),
    )

    decoded = decode_sink_effect_returned_result(SinkEffectAttemptAction.COMMIT, canonical_json(encode_sink_effect_returned_result(stored)))

    assert decoded == stored
    assert type(decoded.evidence["count"]) is int
