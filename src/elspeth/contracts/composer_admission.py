"""Value-free evidence of a Composer operation at the point of admission."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import TypedDict
from uuid import UUID, uuid4

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, canonical_json_loads, is_lower_sha256_hex, stable_hash

_SCHEMA = "composer.admitted-operation.v1"
_INVALID = "Invalid Composer admitted operation"


def _require_digest(value: str) -> None:
    if type(value) is not str or not is_lower_sha256_hex(value):
        raise AuditIntegrityError(_INVALID)


def require_admission_reference(value: JsonValue) -> str:
    """Accept only the opaque name of one admission. It says nothing about the arguments."""
    if type(value) is not str:
        raise AuditIntegrityError(_INVALID)
    try:
        canonical = str(UUID(value))
    except ValueError as exc:
        raise AuditIntegrityError(_INVALID) from exc
    if canonical != value:
        raise AuditIntegrityError(_INVALID)
    return value


class AdmissionRecord(TypedDict):
    """Stored form of one admission beside the complete arguments it covers."""

    reference: str
    canonical: str
    hash: str


def session_admission_subject(session_id: str) -> str:
    """Return the subject of every admission made for one web session."""
    return stable_hash({"session_scope": f"session:{session_id}"})


@dataclass(frozen=True, slots=True)
class AdmissionScope:
    """Stable subject and input revision, with explicit nulls for inapplicable scopes."""

    subject_hash: str
    version: int
    content_hash: str
    policy_hash: str | None
    baseline_hash: str | None

    def __post_init__(self) -> None:
        if type(self.version) is not int or not 1 <= self.version < 2**53:
            raise AuditIntegrityError(_INVALID)
        _require_digest(self.subject_hash)
        _require_digest(self.content_hash)
        if self.policy_hash is not None:
            _require_digest(self.policy_hash)
        if self.baseline_hash is not None:
            _require_digest(self.baseline_hash)


def _optional_digest(value: JsonValue) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise AuditIntegrityError(_INVALID)
    return value


def _restore_scope(scope: JsonValue) -> AdmissionScope:
    if type(scope) is not dict or scope.keys() != {"subject_hash", "version", "content_hash", "policy_hash", "baseline_hash"}:
        raise AuditIntegrityError(_INVALID)
    subject_hash, version, content_hash = scope["subject_hash"], scope["version"], scope["content_hash"]
    if type(subject_hash) is not str or type(version) is not int or type(content_hash) is not str:
        raise AuditIntegrityError(_INVALID)
    return AdmissionScope(
        subject_hash=subject_hash,
        version=version,
        content_hash=content_hash,
        policy_hash=_optional_digest(scope["policy_hash"]),
        baseline_hash=_optional_digest(scope["baseline_hash"]),
    )


@dataclass(frozen=True, slots=True)
class AdmittedOperation:
    """Commit to effective arguments and meaningful presence independently of the physical call.

    ``reference`` names this admission in records that must not reveal
    anything derived from the arguments. It is no part of the meaning, so two
    admissions of the same change are equal and have different references.
    """

    tool_name: str
    arguments_hash: str
    scope: AdmissionScope
    reference: str = field(default_factory=lambda: str(uuid4()), compare=False, kw_only=True)
    canonical: str = field(init=False, repr=False)
    digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.scope) is not AdmissionScope or type(self.tool_name) is not str or not self.tool_name.strip():
            raise AuditIntegrityError(_INVALID)
        if any("\ud800" <= char <= "\udfff" for char in self.tool_name):
            raise AuditIntegrityError(_INVALID)
        _require_digest(self.arguments_hash)
        require_admission_reference(self.reference)
        canonical = canonical_json(
            {"schema": _SCHEMA, "tool_name": self.tool_name, "arguments_hash": self.arguments_hash, "scope": asdict(self.scope)}
        )
        object.__setattr__(self, "canonical", canonical)
        object.__setattr__(self, "digest", hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def to_record(self) -> AdmissionRecord:
        return {"reference": self.reference, "canonical": self.canonical, "hash": self.digest}

    @classmethod
    def from_session_record(cls, record: JsonValue | AdmissionRecord, *, tool_name: str, session_id: str) -> AdmittedOperation:
        """Restore one admission from the evidence of the session that owns it."""
        if type(record) is not dict or record.keys() != {"reference", "canonical", "hash"}:
            raise AuditIntegrityError(_INVALID)
        canonical, digest = record["canonical"], record["hash"]
        if type(canonical) is not str or type(digest) is not str:
            raise AuditIntegrityError(_INVALID)
        operation = cls.from_record(canonical, digest, tool_name=tool_name, reference=require_admission_reference(record["reference"]))
        if operation.scope.subject_hash != session_admission_subject(session_id):
            raise AuditIntegrityError(_INVALID)
        return operation

    @classmethod
    def from_record(cls, canonical: str, digest: str, *, tool_name: str, reference: str) -> AdmittedOperation:
        """Verify the stored pair and its tool. The owner compares the scope with its own evidence."""
        if type(canonical) is not str or type(tool_name) is not str:
            raise AuditIntegrityError(_INVALID)
        _require_digest(digest)
        try:
            document = canonical_json_loads(canonical)
        except (ValueError, RecursionError):
            # Keep the decoder's input and exception chain out of the audit error.
            document = None
        if type(document) is not dict or document.keys() != {"schema", "tool_name", "arguments_hash", "scope"}:
            raise AuditIntegrityError(_INVALID)
        if document["schema"] != _SCHEMA or document["tool_name"] != tool_name:
            raise AuditIntegrityError(_INVALID)
        operation = cls(tool_name, document["arguments_hash"], _restore_scope(document["scope"]), reference=reference)
        # Exact reconstruction also rejects duplicate keys at either level, even with identical values.
        if operation.canonical != canonical or operation.digest != digest:
            raise AuditIntegrityError(_INVALID)
        return operation


class AdmissionScopeRecord(TypedDict):
    """Stored form of the scope of one admission."""

    subject_hash: str
    version: int
    content_hash: str
    policy_hash: str | None
    baseline_hash: str | None


class AdmissionEvidenceRecord(TypedDict):
    """Stored form of one admission in the private evidence of its call."""

    reference: str
    arguments_hash: str | None
    scope: AdmissionScopeRecord


@dataclass(frozen=True, slots=True)
class AdmissionEvidence:
    """What private evidence keeps of an admission.

    The evidence record that holds it decides whether ``arguments_hash`` may be
    present. The reference and the scope always are.
    """

    reference: str
    arguments_hash: str | None
    scope: AdmissionScope

    def __post_init__(self) -> None:
        require_admission_reference(self.reference)
        if type(self.scope) is not AdmissionScope:
            raise AuditIntegrityError(_INVALID)
        if self.arguments_hash is not None:
            _require_digest(self.arguments_hash)

    def to_dict(self) -> AdmissionEvidenceRecord:
        return {
            "reference": self.reference,
            "arguments_hash": self.arguments_hash,
            "scope": {
                "subject_hash": self.scope.subject_hash,
                "version": self.scope.version,
                "content_hash": self.scope.content_hash,
                "policy_hash": self.scope.policy_hash,
                "baseline_hash": self.scope.baseline_hash,
            },
        }

    @classmethod
    def from_dict(cls, record: JsonValue) -> AdmissionEvidence:
        if type(record) is not dict or record.keys() != AdmissionEvidenceRecord.__annotations__.keys():
            raise AuditIntegrityError(_INVALID)
        return cls(
            reference=require_admission_reference(record["reference"]),
            arguments_hash=_optional_digest(record["arguments_hash"]),
            scope=_restore_scope(record["scope"]),
        )


def require_same_change(expected: AdmittedOperation, actual: AdmittedOperation, *, state_bound: bool) -> None:
    """Refuse an attempt that is not the change its owner recorded.

    Current policy is revalidated by the attempt itself and may legitimately
    differ. ``state_bound`` is false only for a tool that never reads or
    changes the graph, whose attempt may start from a later graph state.
    """
    if (
        actual.tool_name != expected.tool_name
        or actual.arguments_hash != expected.arguments_hash
        or actual.scope.subject_hash != expected.scope.subject_hash
        or (state_bound and (actual.scope.version != expected.scope.version or actual.scope.content_hash != expected.scope.content_hash))
    ):
        raise AuditIntegrityError("The admitted operation differs from the recorded change")
