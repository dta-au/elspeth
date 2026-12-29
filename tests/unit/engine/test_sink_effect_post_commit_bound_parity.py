"""No bound applied after a sink commits is stricter than the check inside its commit.

The database sink builds its ``SinkEffectCommitResult`` inside its write
transaction, so a result that fails to construct rolls the rows back. After
the commit, the engine records the result as an effect-level attempt record
(``encode_sink_effect_returned_result`` passed straight into
``SinkEffectAttemptResult``), and a resume records the sink's applied
reconcile, built from the same descriptor and evidence. If either record could
fail for a result that constructed, the rows would be written and the run could
not finish. These tests build both records with the production encoder and
constructors, composed as the executor and the database sink compose them,
and never through the shared record body helper.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

import pytest

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import SinkEffectAttemptResult, SinkEffectCommitResult, SinkEffectReconcileResult
from elspeth.contracts.url import SanitizedDatabaseUrl
from elspeth.core.landscape.execution.sink_effect_attempt_results import encode_sink_effect_returned_result

_LIMIT = 64 * 1024
_ATTEMPT_ID = "a" * 64
_ACCEPTED = tuple(range(0, 40))
_DIVERTED = tuple(range(40, 50))
_ORDINAL_KEYS = frozenset({"accepted_ordinals", "diverted_ordinals"})
_MEMBER_LISTS = _ORDINAL_KEYS | {"diversion_attribution"}
# A small write, and one whose member lists alone take far more than 64 KiB.
_SPLITS = {"50 members": (_ACCEPTED, _DIVERTED), "20000 members": (tuple(range(16_000)), tuple(range(16_000, 20_000)))}

type _Split = tuple[tuple[int, ...], tuple[int, ...]]


@pytest.fixture(params=_SPLITS.values(), ids=_SPLITS)
def split(request: pytest.FixtureRequest) -> _Split:
    accepted, diverted = request.param
    return accepted, diverted


def _descriptor() -> ArtifactDescriptor:
    return ArtifactDescriptor.for_database(
        url=SanitizedDatabaseUrl.from_raw_url("sqlite:///output/deals.db"),
        table="high_value_deals",
        content_hash="0" * 64,
        payload_size=1,
        row_count=len(_ACCEPTED),
    )


def _evidence(split: _Split, pad: int) -> dict[str, object]:
    accepted, diverted = split
    return {
        "accepted_ordinals": list(accepted),
        "diverted_ordinals": list(diverted),
        "diversion_attribution": [{"error_hash": "b" * 16, "ordinal": ordinal, "reason_hash": "a" * 64} for ordinal in diverted],
        "pad": "x" * pad,
    }


def _commit(split: _Split, pad: int) -> SinkEffectCommitResult:
    accepted, diverted = split
    return SinkEffectCommitResult(
        descriptor=_descriptor(), evidence=_evidence(split, pad), accepted_ordinals=accepted, diverted_ordinals=diverted
    )


def _reconcile(split: _Split, pad: int) -> SinkEffectReconcileResult:
    accepted, diverted = split
    return SinkEffectReconcileResult.applied(
        _descriptor(), evidence=_evidence(split, pad), accepted_ordinals=accepted, diverted_ordinals=diverted
    )


def _applied_reconcile(result: SinkEffectCommitResult) -> SinkEffectReconcileResult:
    """The database sink's applied reconcile (database_sink.py reconcile_effect)."""
    return SinkEffectReconcileResult.applied(
        result.descriptor,
        evidence=result.evidence,
        accepted_ordinals=result.accepted_ordinals,
        diverted_ordinals=result.diverted_ordinals,
    )


def _record(result: SinkEffectCommitResult | SinkEffectReconcileResult) -> SinkEffectAttemptResult:
    """The engine's effect-level attempt record (engine/executors/sink_effects.py)."""
    assert result.accepted_ordinals is not None and result.diverted_ordinals is not None
    return SinkEffectAttemptResult(
        attempt_id=_ATTEMPT_ID,
        evidence=encode_sink_effect_returned_result(result),
        latency_ms=1.0,
        member_scoped=False,
        effect_member_ordinals=frozenset((*result.accepted_ordinals, *result.diverted_ordinals)),
    )


def _size(value: Mapping[str, object]) -> int:
    return len(canonical_json(value).encode("utf-8"))


def _bounded_bytes(result: SinkEffectCommitResult | SinkEffectReconcileResult) -> int:
    """Bytes the 64 KiB bound counts: the record without the lists that hold one fact per member."""
    envelope = {key: value for key, value in encode_sink_effect_returned_result(result).items() if key not in _ORDINAL_KEYS}
    evidence = envelope["evidence"]
    assert isinstance(evidence, Mapping)
    return _size({**envelope, "evidence": {key: value for key, value in evidence.items() if key not in _MEMBER_LISTS}})


def _fitting_pads(split: _Split) -> tuple[int, int]:
    """The longest pad that fills the commit record, and the applied reconcile record, to the bound."""
    small = _commit(split, 0)
    return _LIMIT - _bounded_bytes(small), _LIMIT - _bounded_bytes(_applied_reconcile(small))


def test_the_reconcile_record_is_larger_than_the_commit_record(split: _Split) -> None:
    commit, reconcile = _fitting_pads(split)
    assert 0 < reconcile < commit


def test_the_bound_does_not_depend_on_the_members() -> None:
    small, large = (_fitting_pads(split) for split in _SPLITS.values())
    assert small == large
    assert _size(_evidence(_SPLITS["20000 members"], 0)) > 5 * _LIMIT


def test_a_commit_result_whose_commit_record_is_over_the_bound_fails_at_construction(split: _Split) -> None:
    commit, _ = _fitting_pads(split)
    assert _size({"pad": "x" * (commit + 1)}) <= _LIMIT, "the evidence alone fits, so only the record bound can refuse it"
    with pytest.raises(ValueError, match="commit result record canonical JSON exceeds the 64 KiB limit"):
        _commit(split, commit + 1)


def test_a_commit_result_whose_reconcile_record_is_over_the_bound_fails_at_construction(split: _Split) -> None:
    commit, reconcile = _fitting_pads(split)
    assert reconcile + 1 <= commit, "the commit record fits; only the reconcile record is over"
    with pytest.raises(ValueError, match="commit result record canonical JSON exceeds the 64 KiB limit"):
        _commit(split, reconcile + 1)


def test_a_reconcile_result_whose_record_is_over_the_bound_fails_at_construction(split: _Split) -> None:
    _, reconcile = _fitting_pads(split)
    assert _bounded_bytes(_reconcile(split, reconcile)) == _LIMIT
    assert _size({"pad": "x" * (reconcile + 1)}) <= _LIMIT
    with pytest.raises(ValueError, match="reconcile result record canonical JSON exceeds the 64 KiB limit"):
        _reconcile(split, reconcile + 1)


@pytest.mark.parametrize("which", ["commit", "reconcile"])
def test_the_attempt_record_counts_the_same_bytes_as_the_result(split: _Split, which: str) -> None:
    """The record's own bound, reached without the result constructor in front of it."""
    commit, reconcile = _fitting_pads(split)
    result: SinkEffectCommitResult | SinkEffectReconcileResult = _commit(split, 0) if which == "commit" else _reconcile(split, 0)
    pad = commit if which == "commit" else reconcile
    envelope = encode_sink_effect_returned_result(result)

    def record(length: int) -> SinkEffectAttemptResult:
        return replace(_record(result), evidence={**envelope, "evidence": _evidence(split, length)})

    record(pad)
    with pytest.raises(ValueError, match="exceeds the 64 KiB limit"):
        record(pad + 1)


def test_every_commit_result_that_constructs_is_recordable_after_the_commit_and_on_reconcile(split: _Split) -> None:
    """Byte by byte across the edge: construction success implies both records succeed."""
    _, edge = _fitting_pads(split)
    constructed: list[int] = []
    refused: list[int] = []
    # Each step of the large split builds about 1 MB of lists several times, so it takes fewer steps.
    reach = 16 if len(split[0]) < 100 else 2
    for pad in range(edge - reach, edge + reach + 1):
        try:
            result = _commit(split, pad)
        except ValueError:
            refused.append(pad)
            continue
        constructed.append(pad)
        _record(result)
        _record(_applied_reconcile(result))
    # Controls: the sweep straddles the edge, and the largest result that
    # constructs fills its reconcile record to the last byte.
    assert constructed and refused
    assert max(constructed) < min(refused)
    assert _bounded_bytes(_applied_reconcile(_commit(split, max(constructed)))) == _LIMIT


# The bound is the attempt record's whole evidence check, not only its size:
# the credential scan over the descriptor and evidence, and its depth limit.
# A known secret form, built here so the literal is never a real credential.
_SECRET_SHAPED = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20


def _descriptor_with_metadata(metadata: dict[str, object]) -> ArtifactDescriptor:
    return replace(_descriptor(), metadata=MappingProxyType(metadata))


def _nested(depth: int) -> dict[str, object]:
    """Evidence holding ``depth`` nested mappings."""
    value: object = 1
    for _ in range(depth):
        value = {"k": value}
    assert type(value) is dict
    return value


def _commit_with(descriptor: ArtifactDescriptor, evidence: dict[str, object]) -> SinkEffectCommitResult:
    return SinkEffectCommitResult(descriptor=descriptor, evidence=evidence, accepted_ordinals=_ACCEPTED, diverted_ordinals=_DIVERTED)


def test_a_commit_result_with_a_credential_shaped_descriptor_fails_at_construction() -> None:
    descriptor = _descriptor_with_metadata({"table": "high_value_deals", "row_count": 40, "note": _SECRET_SHAPED})
    with pytest.raises(ValueError, match="commit result record must be credential-free"):
        _commit_with(descriptor, {})


def test_a_reconcile_result_with_a_credential_shaped_descriptor_fails_at_construction() -> None:
    descriptor = _descriptor_with_metadata({"table": "high_value_deals", "row_count": 40, "note": _SECRET_SHAPED})
    with pytest.raises(ValueError, match="reconcile result record must be credential-free"):
        SinkEffectReconcileResult.applied(descriptor, evidence={}, accepted_ordinals=_ACCEPTED, diverted_ordinals=_DIVERTED)


def test_evidence_nested_32_deep_fails_at_construction() -> None:
    # The evidence alone passes its own check; inside the record it is one level deeper.
    with pytest.raises(ValueError, match="commit result record must be credential-free"):
        _commit_with(_descriptor(), _nested(32))


@pytest.mark.parametrize(
    ("descriptor", "evidence"),
    [
        pytest.param(_descriptor(), _nested(31), id="evidence-nested-31"),
        pytest.param(_descriptor_with_metadata({"table": "t", "row_count": 3}), {}, id="clean-descriptor"),
    ],
)
def test_a_commit_result_that_constructs_has_recordable_attempt_records(
    descriptor: ArtifactDescriptor, evidence: dict[str, object]
) -> None:
    result = _commit_with(descriptor, evidence)
    _record(result)
    _record(_applied_reconcile(result))
