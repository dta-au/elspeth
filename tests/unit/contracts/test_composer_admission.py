"""The admitted operation persists only value-free commitments and scope."""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from elspeth.contracts.composer_admission import AdmissionEvidence, AdmissionScope, AdmittedOperation, require_admission_reference
from elspeth.contracts.errors import AuditIntegrityError

_TOOL = "inspect_π"
_ARGUMENTS = "a" * 64
_SUBJECT = "b" * 64
_CONTENT = "c" * 64
_POLICY = "d" * 64
_BASELINE = "e" * 64
_REFERENCE = "0d9f1c1e-7c1b-4b52-9d7e-2f0a5f0c8b11"
_RECORD = (
    f'{{"arguments_hash":"{_ARGUMENTS}","schema":"composer.admitted-operation.v1",'
    f'"scope":{{"baseline_hash":null,"content_hash":"{_CONTENT}","policy_hash":"{_POLICY}",'
    f'"subject_hash":"{_SUBJECT}","version":7}},"tool_name":"{_TOOL}"}}'
)


def _digest(record: str) -> str:
    return hashlib.sha256(record.encode("utf-8")).hexdigest()


def _operation() -> AdmittedOperation:
    return AdmittedOperation(_TOOL, _ARGUMENTS, AdmissionScope(_SUBJECT, 7, _CONTENT, _POLICY, None), reference=_REFERENCE)


def test_a_reference_names_one_admission_and_is_no_part_of_its_meaning() -> None:
    first, second = (AdmittedOperation(_TOOL, _ARGUMENTS, _operation().scope) for _ in range(2))
    assert first.reference != second.reference
    assert (first, first.canonical, first.digest) == (second, second.canonical, second.digest)
    assert first.reference not in first.canonical
    restored = AdmittedOperation.from_record(first.canonical, first.digest, tool_name=_TOOL, reference=first.reference)
    assert restored.reference == first.reference


@pytest.mark.parametrize("reference", ["", "canary", _REFERENCE.upper(), "{" + _REFERENCE + "}", _ARGUMENTS, None, 1])
def test_a_malformed_reference_is_refused(reference: object) -> None:
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$"):
        require_admission_reference(reference)
    evidence = AdmissionEvidence(_REFERENCE, _ARGUMENTS, _operation().scope).to_dict()
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$"):
        AdmissionEvidence.from_dict({**evidence, "reference": reference})


@pytest.mark.parametrize("arguments_hash", [_ARGUMENTS, None])
def test_private_admission_evidence_round_trips_with_and_without_its_arguments_hash(arguments_hash: str | None) -> None:
    evidence = AdmissionEvidence(_REFERENCE, arguments_hash, _operation().scope)
    assert AdmissionEvidence.from_dict(json.loads(json.dumps(evidence.to_dict()))) == evidence


def test_private_admission_evidence_stores_every_field_of_its_scope_in_order() -> None:
    scope = replace(_operation().scope, baseline_hash=_BASELINE)
    stored = AdmissionEvidence(_REFERENCE, _ARGUMENTS, scope).to_dict()
    assert json.dumps(stored) == json.dumps({"reference": _REFERENCE, "arguments_hash": _ARGUMENTS, "scope": asdict(scope)})


@pytest.mark.parametrize(
    "change",
    [{"arguments_hash": _ARGUMENTS.upper()}, {"arguments_hash": 1}, {"scope": None}, {"scope": {}}, {"digest": _CONTENT}],
)
def test_malformed_private_admission_evidence_is_refused(change: dict[str, object]) -> None:
    record = {**AdmissionEvidence(_REFERENCE, _ARGUMENTS, _operation().scope).to_dict(), **change}
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$"):
        AdmissionEvidence.from_dict(record)


def test_exact_canonical_bytes_and_immutable_round_trip() -> None:
    operation = _operation()
    assert operation.canonical == _RECORD
    assert operation.digest == _digest(_RECORD)
    assert AdmittedOperation.from_record(_RECORD, _digest(_RECORD), tool_name=_TOOL, reference=_REFERENCE) == operation
    with pytest.raises(FrozenInstanceError):
        del operation.digest
    with pytest.raises(FrozenInstanceError):
        del operation.scope.version


def test_each_semantic_component_affects_identity() -> None:
    op = _operation()
    variants = (
        op,
        replace(op, tool_name="other"),
        replace(op, arguments_hash=_CONTENT),
        replace(op, scope=replace(op.scope, subject_hash=_CONTENT)),
        replace(op, scope=replace(op.scope, version=8)),
        replace(op, scope=replace(op.scope, content_hash=_SUBJECT)),
        replace(op, scope=replace(op.scope, policy_hash=None)),
        replace(op, scope=replace(op.scope, baseline_hash=_BASELINE)),
    )
    assert len({item.digest for item in variants}) == len(variants)
    for item in variants:
        restored = AdmittedOperation.from_record(item.canonical, item.digest, tool_name=item.tool_name, reference=item.reference)
        assert restored == item


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("v1", "v2"),
        ('"schema"', '"private":"canary","schema"'),
        ('"baseline_hash":null,', ""),
        ('"policy_hash"', '"private":"canary","policy_hash"'),
        ('"scope":', '"scope":{}, "scope":'),
        ('"version":7', '"version":7,"version":7'),
        ('"version":7', '"version":7.0'),
        ('"version":7', '"version":true'),
        ('"version":7', '"version":NaN'),
        ('"version":7', '"version":9007199254740992'),
        (_SUBJECT, _SUBJECT.upper()),
        (_CONTENT, "canary"),
        (_POLICY, _POLICY[:-1]),
        (_ARGUMENTS, _ARGUMENTS.upper()),
        ("null", "false"),
        ("π", r"\u03c0"),
        ("π", r"\ud800"),
        (",", ", "),
        (_RECORD, "[]"),
        (_RECORD, "canary"),
        (_RECORD, "[" * 2000 + "]" * 2000),
    ],
)
def test_even_rehashed_invalid_records_fail_without_exposing_values(old: str, new: str) -> None:
    record = _RECORD.replace(old, new)
    assert record != _RECORD
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$") as caught:
        AdmittedOperation.from_record(record, _digest(record), tool_name=_TOOL, reference=_REFERENCE)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("digest", "tool"),
    [(_CONTENT, _TOOL), (_digest(_RECORD).upper(), _TOOL), (_digest(_RECORD), "other")],
)
def test_durable_pair_must_match_its_digest_and_tool(digest: str, tool: str) -> None:
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$"):
        AdmittedOperation.from_record(_RECORD, digest, tool_name=tool, reference=_REFERENCE)


@pytest.mark.parametrize("invalid", [0, -1, True, 1.0, 2**53])
def test_version_is_exact_positive_and_canonical(invalid: int) -> None:
    op = _operation()
    with pytest.raises(AuditIntegrityError):
        replace(op.scope, version=invalid)


@pytest.mark.parametrize("tool", ["", " \t", "\ud800"])
def test_invalid_tool_before_storage(tool: str) -> None:
    with pytest.raises(AuditIntegrityError, match=r"^Invalid Composer admitted operation$"):
        replace(_operation(), tool_name=tool)
