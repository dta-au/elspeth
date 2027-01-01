"""The per-member lists of effect evidence are bounded by the effect's members, not by bytes.

``accepted_ordinals``, ``diverted_ordinals`` and ``diversion_attribution`` hold
one fact per row of a write. A byte limit on them limits the rows one write can
hold. They leave the 64 KiB bound only in one exact shape, which every carrier
checks: the plan, the commit and reconcile results, the attempt record and the
finalize request. Everything else in the evidence keeps the bound.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from hashlib import sha256
from typing import Any

import pytest

from elspeth.contracts import sink_effects
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    SinkEffectAttemptAction,
    SinkEffectAttemptResult,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectFinalizationMember,
    SinkEffectFinalizeRequest,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import (
    decode_sink_effect_returned_result,
    encode_sink_effect_returned_result,
)

_LIMIT = 64 * 1024
_DESCRIPTOR = ArtifactDescriptor(artifact_type="file", path_or_uri="/safe/output.csv", content_hash="abc123", size_bytes=12)


def _attribution(ordinals: range | list[int]) -> list[dict[str, object]]:
    return [{"error_hash": f"{ordinal:016x}", "ordinal": ordinal, "reason_hash": f"{ordinal:064x}"} for ordinal in ordinals]


def _evidence(accepted: int, diverted: int) -> dict[str, object]:
    refused = range(accepted, accepted + diverted)
    return {
        "accepted_ordinals": list(range(accepted)),
        "diverted_ordinals": list(refused),
        "diversion_attribution": _attribution(refused),
        "schema": "test-evidence-v1",
    }


def _plan(evidence: Mapping[str, object], *, input_kind: SinkEffectInputKind = SinkEffectInputKind.PIPELINE_MEMBERS) -> SinkEffectPlan:
    return SinkEffectPlan(
        effect_id="effect-1",
        protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
        input_kind=input_kind,
        descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED,
        inspection_mode=SinkEffectInspectionMode.INSPECTED,
        target="https://storage.example.test/object",
        plan_hash="plan-hash",
        payload_hash="payload-hash",
        expected_descriptor=_DESCRIPTOR,
        safe_evidence=evidence,
    )


def _ordinals(evidence: Mapping[str, Any]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The partition a sink states beside its evidence."""
    return tuple(evidence["accepted_ordinals"]), tuple(evidence["diverted_ordinals"])


def _commit(evidence: Mapping[str, Any]) -> SinkEffectCommitResult:
    accepted, diverted = _ordinals(evidence)
    return SinkEffectCommitResult(descriptor=_DESCRIPTOR, evidence=evidence, accepted_ordinals=accepted, diverted_ordinals=diverted)


def _reconcile(evidence: Mapping[str, Any]) -> SinkEffectReconcileResult:
    accepted, diverted = _ordinals(evidence)
    return SinkEffectReconcileResult.applied(_DESCRIPTOR, evidence=evidence, accepted_ordinals=accepted, diverted_ordinals=diverted)


def _finalize(evidence: Mapping[str, Any]) -> SinkEffectFinalizeRequest:
    accepted, diverted = _ordinals(evidence)
    return SinkEffectFinalizeRequest(
        effect_id="e" * 64,
        lease_owner="worker",
        generation=1,
        descriptor=_DESCRIPTOR,
        publication_performed=True,
        publication_evidence_kind="returned",
        accepted_ordinals=accepted,
        diverted_ordinals=diverted,
        evidence=evidence,
        members=tuple(
            SinkEffectFinalizationMember(
                ordinal=ordinal, output_data={}, duration_ms=0.0, outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW
            )
            for ordinal in accepted
        ),
        attempt_id="a" * 64,
    )


def _attempt(evidence: Mapping[str, Any]) -> SinkEffectAttemptResult:
    """An attempt record around returned evidence, with every named ordinal a member."""
    return SinkEffectAttemptResult(
        attempt_id="a" * 64,
        evidence={"evidence": dict(evidence)},
        latency_ms=1.0,
        member_scoped=False,
        effect_member_ordinals=frozenset(range(100_000)),
    )


_CARRIERS: dict[str, Callable[[Mapping[str, Any]], object]] = {
    "plan": _plan,
    "commit": _commit,
    "reconcile": _reconcile,
    "finalize": _finalize,
    "attempt": _attempt,
}


@pytest.mark.parametrize("carrier", _CARRIERS)
@pytest.mark.parametrize(("accepted", "diverted"), [(13_500, 0), (0, 600), (13_500, 600)], ids=["accepted", "refused", "both"])
def test_every_carrier_holds_more_rows_than_64_kib_of_lists(carrier: str, accepted: int, diverted: int) -> None:
    evidence = _evidence(accepted, diverted)
    assert len(canonical_json(evidence)) > _LIMIT

    _CARRIERS[carrier](evidence)


@pytest.mark.parametrize("carrier", _CARRIERS)
def test_other_evidence_beside_the_lists_keeps_the_byte_bound(carrier: str) -> None:
    with pytest.raises(ValueError, match="exceeds the 64 KiB limit"):
        _CARRIERS[carrier]({**_evidence(2, 1), "blob": "x" * _LIMIT})


@pytest.mark.parametrize("carrier", _CARRIERS)
def test_other_evidence_beside_the_lists_keeps_the_credential_scan(carrier: str) -> None:
    with pytest.raises(ValueError, match="must be credential-free"):
        _CARRIERS[carrier]({**_evidence(2, 1), "note": "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20})


_REFUSED: dict[str, dict[str, object]] = {
    "a repeated ordinal": {"accepted_ordinals": [0, 0]},
    "an ordinal in both lists": {"accepted_ordinals": [0, 1, 2]},
    "an ordinal left out": {"accepted_ordinals": [0]},
    "an ordinal no member has": {"accepted_ordinals": [0, 7]},
    "a descending list": {"accepted_ordinals": [1, 0]},
    "a negative ordinal": {"accepted_ordinals": [-1, 0, 1]},
    "a bool ordinal": {"accepted_ordinals": [0, True]},
    "a text ordinal": {"accepted_ordinals": [0, "1"]},
    "a number that is no int": {"accepted_ordinals": [0, 1.0]},
    "no attribution for a refused row": {"diversion_attribution": []},
    "attribution of another row": {"diversion_attribution": _attribution([1])},
    "attribution named twice": {"diversion_attribution": _attribution([2, 2])},
    "an unknown attribution field": {"diversion_attribution": [{**_attribution([2])[0], "note": "text"}]},
    "a missing attribution field": {"diversion_attribution": [{"ordinal": 2, "reason_hash": "0" * 64}]},
    "a bool as the attributed ordinal": {"accepted_ordinals": [], "diverted_ordinals": [0], "diversion_attribution": _attribution([False])},
    "a reason hash that is no text": {"diversion_attribution": [{**_attribution([2])[0], "reason_hash": 7}]},
    "an error hash that is no text": {"diversion_attribution": [{**_attribution([2])[0], "error_hash": 7}]},
    "a reason hash in upper case": {"diversion_attribution": [{**_attribution([2])[0], "reason_hash": "D" * 64}]},
    "a reason hash that is not hex": {"diversion_attribution": [{**_attribution([2])[0], "reason_hash": "sk-" + "a" * 61}]},
    "an error hash that is not hex": {"diversion_attribution": [{**_attribution([2])[0], "error_hash": "G" * 16}]},
    "an error hash that is too long": {"diversion_attribution": [{**_attribution([2])[0], "error_hash": "0" * 17}]},
}


# Every carrier with its own partition stated correctly, so only the shape of the evidence can refuse it.
_STATING: dict[str, Callable[[Mapping[str, Any]], object]] = {
    "plan": _plan,
    "attempt": _attempt,
    "commit": lambda evidence: SinkEffectCommitResult(
        descriptor=_DESCRIPTOR, evidence=evidence, accepted_ordinals=(0, 1), diverted_ordinals=(2,)
    ),
    "reconcile": lambda evidence: SinkEffectReconcileResult.applied(
        _DESCRIPTOR, evidence=evidence, accepted_ordinals=(0, 1), diverted_ordinals=(2,)
    ),
    "finalize": lambda evidence: replace(_finalize(_evidence(2, 1)), evidence=evidence),
}


@pytest.mark.parametrize("carrier", _STATING)
@pytest.mark.parametrize("change", _REFUSED.values(), ids=_REFUSED)
def test_lists_in_any_other_shape_are_refused(carrier: str, change: dict[str, object]) -> None:
    evidence = _evidence(2, 1)
    _STATING[carrier](evidence)

    with pytest.raises(ValueError, match=r"_ordinals|diversion_attribution"):
        _STATING[carrier]({**evidence, **change})


@pytest.mark.parametrize("carrier", _STATING)
@pytest.mark.parametrize("dropped", ["accepted_ordinals", "diverted_ordinals"])
def test_one_ordinal_list_without_the_other_is_refused(carrier: str, dropped: str) -> None:
    evidence = {key: value for key, value in _evidence(2, 1).items() if key != dropped}
    with pytest.raises(ValueError, match="must name accepted_ordinals and diverted_ordinals together"):
        _STATING[carrier](evidence)


@pytest.mark.parametrize("carrier", _STATING)
@pytest.mark.parametrize("key", ["accepted_ordinals", "diverted_ordinals"])
@pytest.mark.parametrize("value", ["01", {}, None, 0], ids=["text", "mapping", "none", "number"])
def test_a_value_that_is_no_list_is_not_a_list_of_ordinals(carrier: str, key: str, value: object) -> None:
    with pytest.raises(TypeError, match="must be a list of ordinals"):
        _STATING[carrier]({**_evidence(2, 1), key: value})


@pytest.mark.parametrize("carrier", _STATING)
@pytest.mark.parametrize("value", ["2", {}, None, ["bad"]], ids=["text", "mapping", "none", "text entry"])
def test_a_value_that_is_no_list_of_entries_is_not_an_attribution(carrier: str, value: object) -> None:
    with pytest.raises(ValueError, match="diversion_attribution"):
        _STATING[carrier]({**_evidence(2, 1), "diversion_attribution": value})


@pytest.mark.parametrize("build", [SinkEffectCommitResult, SinkEffectReconcileResult.applied], ids=["commit", "reconcile"])
def test_evidence_naming_other_members_than_its_result_is_refused(build: Callable[..., object]) -> None:
    with pytest.raises(ValueError, match="names other accepted or diverted members"):
        build(descriptor=_DESCRIPTOR, evidence=_evidence(2, 1), accepted_ordinals=(0,), diverted_ordinals=(1, 2))


def test_finalization_evidence_naming_other_members_than_its_request_is_refused() -> None:
    request = _finalize(_evidence(2, 1))
    with pytest.raises(ValueError, match="names other accepted or diverted members"):
        SinkEffectFinalizeRequest(
            effect_id=request.effect_id,
            lease_owner=request.lease_owner,
            generation=request.generation,
            descriptor=request.descriptor,
            publication_performed=True,
            publication_evidence_kind="returned",
            accepted_ordinals=(0, 1),
            diverted_ordinals=(2,),
            evidence=_evidence(1, 2),
            members=request.members,
            attempt_id=request.attempt_id,
        )


def test_an_attempt_record_naming_members_the_effect_does_not_have_is_refused() -> None:
    def record(members: frozenset[int] | None, **top_level: object) -> SinkEffectAttemptResult:
        return SinkEffectAttemptResult(
            attempt_id="a" * 64,
            evidence={"evidence": _evidence(2, 1), **top_level},
            latency_ms=1.0,
            member_scoped=False,
            effect_member_ordinals=members,
        )

    record(frozenset(range(3)), accepted_ordinals=[0, 1], diverted_ordinals=[2])
    with pytest.raises(ValueError, match="diverted_ordinals names an ordinal outside the effect's members"):
        record(frozenset(range(2)))
    with pytest.raises(ValueError, match="requires effect_member_ordinals"):
        record(None)
    with pytest.raises(ValueError, match="differs from the record's own list"):
        record(frozenset(range(3)), accepted_ordinals=[0], diverted_ordinals=[1, 2])


def _member(ordinal: int) -> SinkEffectMember:
    row = {"id": ordinal}
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{ordinal}",
        row_id=f"row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json="[]",
        lineage_hash=sha256(b"[]").hexdigest(),
        payload_hash=sha256(canonical_json(row).encode()).hexdigest(),
        row=row,
    )


@pytest.mark.parametrize("planned", [2, 4], ids=["one-too-few", "one-too-many"])
def test_a_plan_must_name_exactly_the_members_it_was_asked_to_write(planned: int) -> None:
    members = tuple(_member(ordinal) for ordinal in range(3))
    request = SinkEffectPrepareRequest(
        effect_id="effect-1",
        effect_input=SinkEffectPipelineMembersInput(members, members, len(members)),
        inspection=SinkEffectInspection(mode=SinkEffectInspectionMode.INSPECTED, reference="safe-reference", evidence={}),
    )
    request.validate_plan(_plan(_evidence(2, 1)))
    with pytest.raises(ValueError, match="must cover exactly the effect's members"):
        request.validate_plan(_plan(_evidence(planned, 0)))


def test_only_a_pipeline_plan_may_name_members() -> None:
    empty = {"accepted_ordinals": [], "diverted_ordinals": [], "diversion_attribution": []}
    _plan(empty, input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT)
    with pytest.raises(ValueError, match="only a pipeline-members plan"):
        _plan(_evidence(1, 0), input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT)


def test_the_credential_scan_reads_every_value_of_the_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shape check already refuses text that is not a hash, so the scan is
    # observed at its call: the lists reach it whole, within its own limits.
    scanned: list[object] = []
    real = sink_effects.find_credential_material

    def record(value: Any, *args: Any, **kwargs: Any) -> object:
        finding = real(value, *args, **kwargs)
        assert finding is None
        scanned.append(deep_thaw(value))
        return finding

    monkeypatch.setattr(sink_effects, "find_credential_material", record)
    evidence = _evidence(700, 600)
    _plan(evidence)
    lists = {key: value for key, value in evidence.items() if key != "schema"}
    assert lists in scanned


@pytest.mark.parametrize("build", [_commit, _reconcile], ids=["commit", "reconcile"])
def test_a_reader_makes_the_same_checks_as_the_writer(build: Callable[[Mapping[str, Any]], Any]) -> None:
    result = build(_evidence(13_500, 600))
    action = SinkEffectAttemptAction.COMMIT if isinstance(result, SinkEffectCommitResult) else SinkEffectAttemptAction.RECONCILE
    record = deep_thaw(encode_sink_effect_returned_result(result))

    assert decode_sink_effect_returned_result(action, canonical_json(record)) == result
    for key, value in (("accepted_ordinals", [0]), ("diversion_attribution", [])):
        changed = {**record, "evidence": {**record["evidence"], key: value}}
        with pytest.raises(LandscapeRecordError, match="incomplete or divergent"):
            decode_sink_effect_returned_result(action, canonical_json(changed))
