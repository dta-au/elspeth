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
_MEMBERS = frozenset((*_ACCEPTED, *_DIVERTED))
_ORDINAL_KEYS = frozenset({"accepted_ordinals", "diverted_ordinals"})


def _descriptor() -> ArtifactDescriptor:
    return ArtifactDescriptor.for_database(
        url=SanitizedDatabaseUrl.from_raw_url("sqlite:///output/deals.db"),
        table="high_value_deals",
        content_hash="0" * 64,
        payload_size=1,
        row_count=len(_ACCEPTED),
    )


def _evidence(pad: int) -> dict[str, object]:
    return {"accepted_ordinals": list(_ACCEPTED), "diverted_ordinals": list(_DIVERTED), "pad": "x" * pad}


def _commit(pad: int) -> SinkEffectCommitResult:
    return SinkEffectCommitResult(
        descriptor=_descriptor(),
        evidence=_evidence(pad),
        accepted_ordinals=_ACCEPTED,
        diverted_ordinals=_DIVERTED,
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
    return SinkEffectAttemptResult(
        attempt_id=_ATTEMPT_ID,
        evidence=encode_sink_effect_returned_result(result),
        latency_ms=1.0,
        member_scoped=False,
        effect_member_ordinals=_MEMBERS,
    )


def _bounded_bytes(result: SinkEffectCommitResult | SinkEffectReconcileResult) -> int:
    """Bytes the effect-level attempt record bounds: its envelope minus top-level ordinals."""
    envelope = encode_sink_effect_returned_result(result)
    return len(canonical_json({key: value for key, value in envelope.items() if key not in _ORDINAL_KEYS}).encode("utf-8"))


def _evidence_bytes(pad: int) -> int:
    return len(canonical_json(_evidence(pad)).encode("utf-8"))


def _overheads() -> tuple[int, int]:
    """(commit record, applied reconcile record) bytes above the evidence, measured on a small result."""
    small = _commit(0)
    return _bounded_bytes(small) - _evidence_bytes(0), _bounded_bytes(_applied_reconcile(small)) - _evidence_bytes(0)


def test_the_reconcile_record_is_larger_than_the_commit_record() -> None:
    commit_overhead, reconcile_overhead = _overheads()
    assert 0 < commit_overhead < reconcile_overhead


def test_a_commit_result_whose_commit_record_is_over_the_bound_fails_at_construction() -> None:
    commit_overhead, _ = _overheads()
    pad = _LIMIT - commit_overhead - _evidence_bytes(0) + 1
    assert _evidence_bytes(pad) <= _LIMIT, "the evidence alone fits, so only the record bound can refuse it"
    with pytest.raises(ValueError, match="commit result record canonical JSON exceeds the 64 KiB limit"):
        _commit(pad)


def test_a_commit_result_whose_reconcile_record_is_over_the_bound_fails_at_construction() -> None:
    commit_overhead, reconcile_overhead = _overheads()
    pad = _LIMIT - reconcile_overhead - _evidence_bytes(0) + 1
    assert _evidence_bytes(pad) + commit_overhead <= _LIMIT, "the commit record fits; only the reconcile record is over"
    with pytest.raises(ValueError, match="commit result record canonical JSON exceeds the 64 KiB limit"):
        _commit(pad)


def test_a_reconcile_result_whose_record_is_over_the_bound_fails_at_construction() -> None:
    _, reconcile_overhead = _overheads()
    pad = _LIMIT - reconcile_overhead - _evidence_bytes(0) + 1
    assert _evidence_bytes(pad) <= _LIMIT
    with pytest.raises(ValueError, match="reconcile result record canonical JSON exceeds the 64 KiB limit"):
        SinkEffectReconcileResult.applied(
            _descriptor(),
            evidence=_evidence(pad),
            accepted_ordinals=_ACCEPTED,
            diverted_ordinals=_DIVERTED,
        )


def test_every_commit_result_that_constructs_is_recordable_after_the_commit_and_on_reconcile() -> None:
    """Byte by byte across the edge: construction success implies both records succeed."""
    _, reconcile_overhead = _overheads()
    edge = _LIMIT - reconcile_overhead - _evidence_bytes(0)
    constructed: list[int] = []
    refused: list[int] = []
    for pad in range(edge - 16, edge + 17):
        try:
            result = _commit(pad)
        except ValueError:
            refused.append(pad)
            continue
        constructed.append(pad)
        _record(result)
        _record(_applied_reconcile(result))
    # Controls: the sweep straddles the edge, and the largest result that
    # constructs is within one byte of filling its reconcile record.
    assert constructed and refused
    assert max(constructed) < min(refused)
    assert _bounded_bytes(_applied_reconcile(_commit(max(constructed)))) == _LIMIT


# The bound is the attempt record's whole evidence check, not only its size:
# the credential scan over the descriptor and evidence, and its depth limit.
# A known secret form, built here so the literal is never a real credential.
_SECRET_SHAPED = "sk-" + "a" * 24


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
