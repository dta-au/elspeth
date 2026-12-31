"""Typed payload references and refusal evidence for a single runtime envelope.

These describe what a consumer can read. They confer no authority to read it.
The publisher verifies each file and records its use at each accepted location.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, is_lower_sha256_hex


class DependencyKind(StrEnum):
    SOURCE = "source"
    SCALAR = "scalar"
    MULTIPART = "multipart"
    IMAGE = "image"
    FETCH = "fetch"
    PROCESSED = "processed"
    PDF = "pdf"
    ROUTING = "routing"
    DYNAMIC = "dynamic"


# References that a step reads from row data. The other kinds are evidence that
# a plugin or the engine wrote, so a defect there is not a fact about the row.
ROW_READ_KINDS = frozenset({DependencyKind.SCALAR, DependencyKind.MULTIPART, DependencyKind.IMAGE})


class DependencyFailure(StrEnum):
    MISSING_FIELD = "missing_field"
    MISSING_BLOB_REF_FIELD = "missing_blob_ref_field"
    NON_STRING_REF = "non_string_ref"
    INVALID_BLOB_REF = "invalid_blob_ref"
    INVALID_PAYLOAD_REF = "invalid_payload_ref"
    UNSUPPORTED_CONTENT_TYPE = "unsupported_content_type"
    EMPTY_IMAGE_LIST = "empty_image_list"
    UNMAPPED_IMAGE_MIME = "unmapped_image_mime"
    TOO_MANY_IMAGES = "too_many_images"
    INVALID_MULTIPART = "invalid_multipart"
    BODY_TOO_LARGE = "body_too_large"
    SOURCE_MISMATCH = "source_mismatch"
    UNREGISTERED_PAYLOAD = "unregistered_payload"
    NOT_YET_VISIBLE = "not_yet_visible"


def _validate_location(node_id: str, field: str, kind: DependencyKind, index: int | None) -> None:
    if any(type(name) is not str or not name or "\x00" in name for name in (node_id, field)):
        raise ValueError("Invalid payload dependency node or field")
    if type(kind) is not DependencyKind:
        raise ValueError("Invalid payload dependency kind")
    if index is not None and (type(index) is not int or index < 0):
        raise ValueError("Invalid payload dependency index")


@dataclass(frozen=True, slots=True)
class PayloadDependency:
    sha256: str
    node_id: str
    field: str
    kind: DependencyKind
    index: int | None = None

    def __post_init__(self) -> None:
        _validate_location(self.node_id, self.field, self.kind, self.index)
        if type(self.sha256) is not str or not is_lower_sha256_hex(self.sha256):
            raise ValueError("Invalid payload dependency SHA-256")
        if self.index is None and self.kind in (DependencyKind.MULTIPART, DependencyKind.SOURCE):
            raise ValueError("Missing payload dependency index")
        if self.index is not None and self.kind not in (
            DependencyKind.MULTIPART,
            DependencyKind.SOURCE,
            DependencyKind.IMAGE,
            DependencyKind.PDF,
        ):
            raise ValueError("Unexpected payload dependency index")

    @property
    def location(self) -> str:
        """Unambiguous association field even for names containing delimiters."""
        return canonical_json([self.kind.value, self.node_id, self.field, self.index])


@dataclass(frozen=True, slots=True)
class DependencyRejection:
    """Keep precise audit coordinates without reflecting row contents into errors."""

    node_id: str
    field: str
    kind: DependencyKind
    failure: DependencyFailure
    index: int | None = None
    limit: int | None = None

    def __post_init__(self) -> None:
        _validate_location(self.node_id, self.field, self.kind, self.index)
        if type(self.failure) is not DependencyFailure:
            raise ValueError("Invalid payload dependency refusal")
        if self.limit is not None and (type(self.limit) is not int or self.limit < 1):
            raise ValueError("Invalid payload dependency limit")


class PayloadDependencyError(ValueError):
    """The caller must record the rejected result before publishing runnable work."""

    def __init__(self, manifest: DependencyManifest) -> None:
        super().__init__("Payload dependencies rejected for this envelope")
        self.manifest = manifest


@dataclass(frozen=True, slots=True)
class DependencyManifest:
    entries: tuple[PayloadDependency, ...] = ()
    rejections: tuple[DependencyRejection, ...] = ()

    def __post_init__(self) -> None:
        if type(self.entries) is not tuple or any(type(entry) is not PayloadDependency for entry in self.entries):
            raise ValueError("Expected typed immutable payload dependencies")
        if type(self.rejections) is not tuple or any(type(error) is not DependencyRejection for error in self.rejections):
            raise ValueError("Expected typed immutable payload refusals")
        if len({entry.location for entry in self.entries}) != len(self.entries):
            raise ValueError("Duplicate payload dependency location")

    @property
    def digests(self) -> frozenset[str]:
        return frozenset(entry.sha256 for entry in self.entries)

    def require_runnable(self) -> DependencyManifest:
        if self.rejections:
            raise PayloadDependencyError(self)
        return self

    def require_row_reads(self) -> DependencyManifest:
        """Allow a refusal only for a reference that a step reads from row data."""
        if any(rejection.kind not in ROW_READ_KINDS for rejection in self.rejections):
            raise PayloadDependencyError(self)
        return self

    def refuse(self, failures: Mapping[str, DependencyFailure]) -> DependencyManifest:
        """Turn the row's references to these digests into typed refusals."""
        refused = tuple(entry for entry in self.entries if entry.sha256 in failures)
        return DependencyManifest(
            tuple(entry for entry in self.entries if entry.sha256 not in failures),
            tuple(DependencyRejection(entry.node_id, entry.field, entry.kind, failures[entry.sha256], entry.index) for entry in refused),
        )

    def require_match(self, recorded: DependencyManifest) -> None:
        """Replay compares the full declaration, including refused locations."""
        if type(recorded) is not DependencyManifest or recorded != self:
            raise AuditIntegrityError("Payload dependency evidence differs from the recorded envelope")

    @classmethod
    def dynamic(cls, sha256: str, *, node_id: str, field: str) -> DependencyManifest:
        """Declare an independent, explicitly configured read for adoption."""
        return cls((PayloadDependency(sha256, node_id, field, DependencyKind.DYNAMIC),))

    @classmethod
    def routing(cls, sha256: str, *, node_id: str, reason_bytes: bytes) -> DependencyManifest:
        """Bind a supplied reason reference to the caller's canonical routing bytes."""
        if type(sha256) is not str or type(reason_bytes) is not bytes or hashlib.sha256(reason_bytes).hexdigest() != sha256:
            raise AuditIntegrityError("Routing reason ref differs from its canonical reason")
        return cls((PayloadDependency(sha256, node_id, "reason_ref", DependencyKind.ROUTING),))


@dataclass(frozen=True, slots=True)
class PublishedRef:
    """A reference in a source run's records, which its owner must have published under this field."""

    owner_key: str
    field_name: str
    ref: str | None
