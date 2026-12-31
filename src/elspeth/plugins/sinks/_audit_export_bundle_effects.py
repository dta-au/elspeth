"""Recoverable publication primitives for audit-export CSV directory bundles.

The bundle is create-only.  Preparation builds and fsyncs an effect-addressed
sibling directory; commit publishes it with Linux ``renameat2`` and
``RENAME_NOREPLACE``.  Recovery credits only an exact tree bound by the durable
plan.  A pre-existing divergent tree is never replaced.
"""

from __future__ import annotations

import csv
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO, BinaryIO, Final, cast
from uuid import uuid4

from elspeth.contracts.audit_export import (
    AUDIT_EXPORT_DELIVERED_MANIFEST_NAME,
    AUDIT_EXPORT_DIRECTORY_BUNDLE_SCHEMA,
    AUDIT_EXPORT_MAX_DELIVERED_BYTES,
    AUDIT_EXPORT_MAX_DELIVERED_FILES,
    AUDIT_EXPORT_PORTABLE_RECORDS_NAME,
    audit_export_directory_bundle_hash,
    audit_export_directory_bundle_manifest,
)
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, canonical_json_loads, stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportFormat,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
    SinkEffectTargetUnavailableError,
)
from elspeth.core.descriptor import close_on_error
from elspeth.core.landscape.formatters import CSVFormatter
from elspeth.plugins.sinks._local_file_effects import _admit_local_file_storage, local_file_storage_bytes

AUDIT_MANIFEST_NAME: Final = AUDIT_EXPORT_DELIVERED_MANIFEST_NAME
AUDIT_RECORDS_NAME: Final = AUDIT_EXPORT_PORTABLE_RECORDS_NAME
BUNDLE_MANIFEST_SCHEMA: Final = AUDIT_EXPORT_DIRECTORY_BUNDLE_SCHEMA
BUNDLE_EVIDENCE_SCHEMA: Final = "audit-export-directory-bundle-plan-v1"
INSPECTION_SCHEMA: Final = "audit-export-directory-bundle-inspection-v1"
MAX_BUNDLE_FILES: Final = AUDIT_EXPORT_MAX_DELIVERED_FILES
MAX_RECORD_TYPE_BYTES: Final = 192
MAX_BUNDLE_BYTES: Final = AUDIT_EXPORT_MAX_DELIVERED_BYTES
_COPY_CHUNK_BYTES: Final = 64 * 1024
_AT_FDCWD: Final = -100
_RENAME_NOREPLACE: Final = 1
_PROBE_PREFIX: Final = ".elspeth-bundle-probe-"
# Crashed-prepare building trees; the trailing ".building-" segment keeps the
# glob disjoint from effect-addressed ".bundle-stage" staging trees.
_BUILDING_GLOB: Final = ".*.elspeth-*.building-*"
_PROBE_STALE_SECONDS: Final = 60 * 60
_PROBE_CLEANUP_LIMIT: Final = 16
_LOWER_HEX_64 = re.compile(r"[0-9a-f]{64}\Z")
_RECORD_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_CSV_FORMULA_PREFIXES: Final = ("=", "+", "-", "@", "\t", "\r", "\n")

# Explicit Linux local-filesystem allowlist.  Network/distributed filesystems
# are intentionally absent because their rename/durability semantics differ.
SUPPORTED_LOCAL_FILESYSTEM_MAGIC: Final[frozenset[int]] = frozenset(
    {
        0xEF53,  # ext2/ext3/ext4
        0x58465342,  # XFS
        0x9123683E,  # Btrfs
        0xF2F52010,  # F2FS
        0x3153464A,  # JFS
        0x2FC12FC1,  # ZFS
        0x01021994,  # tmpfs
        0x858458F6,  # ramfs
        0x794C7630,  # overlayfs (container-local upper layer)
    }
)


class AuditExportBundleError(RuntimeError):
    """Base class for closed bundle-publication failures."""


class AuditExportBundleInputError(AuditExportBundleError):
    """The registered snapshot cannot be represented as an exact CSV bundle."""


class AuditExportBundlePreflightError(AuditExportBundleError):
    """The local platform cannot prove the required publication semantics."""


class AuditExportBundlePreconditionError(AuditExportBundleError):
    """A durable plan or its private staged tree is divergent."""


class AuditExportBundleCollisionError(AuditExportBundleError):
    """The create-only target exists but is not the planned exact tree."""


@dataclass(frozen=True, slots=True)
class AuditExportBundlePreflight:
    target_path: str
    filesystem_magic: int
    device_id: int


@dataclass(frozen=True, slots=True)
class BundleFileEntry:
    relative_path: str
    content_hash: str
    size_bytes: int

    def __post_init__(self) -> None:
        _validate_relative_name(self.relative_path)
        if _LOWER_HEX_64.fullmatch(self.content_hash) is None:
            raise AuditExportBundlePreconditionError("bundle file content_hash must be lowercase SHA-256")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise AuditExportBundlePreconditionError("bundle file size_bytes must be a non-negative exact int")

    def as_mapping(self) -> dict[str, object]:
        return {
            "content_hash": self.content_hash,
            "relative_path": self.relative_path,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_mapping(cls, value: object) -> BundleFileEntry:
        mapping = _closed_mapping(value, {"content_hash", "relative_path", "size_bytes"}, "bundle file entry")
        return cls(
            relative_path=_exact_string(mapping["relative_path"], "relative_path"),
            content_hash=_exact_string(mapping["content_hash"], "content_hash"),
            size_bytes=_non_negative_int(mapping["size_bytes"], "size_bytes"),
        )


@dataclass(frozen=True, slots=True)
class BundlePlanEvidence:
    target_path: str
    staging_path: str
    snapshot_id: str
    manifest_content_ref: str
    manifest_content_hash: str
    manifest_size_bytes: int
    bundle_hash: str
    bundle_size_bytes: int
    files: tuple[BundleFileEntry, ...]

    def __post_init__(self) -> None:
        if _LOWER_HEX_64.fullmatch(self.snapshot_id) is None:
            raise AuditExportBundlePreconditionError("snapshot_id must be lowercase SHA-256")
        if self.manifest_content_ref != f"sha256:{self.manifest_content_hash}":
            raise AuditExportBundlePreconditionError("manifest content ref/hash binding is divergent")
        if _LOWER_HEX_64.fullmatch(self.manifest_content_hash) is None:
            raise AuditExportBundlePreconditionError("manifest content hash must be lowercase SHA-256")
        if type(self.manifest_size_bytes) is not int or self.manifest_size_bytes < 1:
            raise AuditExportBundlePreconditionError("manifest size must be a positive exact int")
        if _LOWER_HEX_64.fullmatch(self.bundle_hash) is None:
            raise AuditExportBundlePreconditionError("bundle_hash must be lowercase SHA-256")
        if type(self.bundle_size_bytes) is not int or not (1 <= self.bundle_size_bytes <= MAX_BUNDLE_BYTES):
            raise AuditExportBundlePreconditionError("bundle size exceeds the closed bound")
        if not (2 <= len(self.files) <= MAX_BUNDLE_FILES):
            raise AuditExportBundlePreconditionError("bundle requires the manifest plus one or more bounded CSV files")
        names = tuple(entry.relative_path for entry in self.files)
        if names != tuple(sorted(names)) or len(names) != len(set(names)):
            raise AuditExportBundlePreconditionError("bundle file manifest must be unique and sorted")
        folded = tuple(name.casefold() for name in names)
        if len(folded) != len(set(folded)):
            raise AuditExportBundlePreconditionError("bundle file manifest contains a case-fold collision")
        manifest_entries = [entry for entry in self.files if entry.relative_path == AUDIT_MANIFEST_NAME]
        if len(manifest_entries) != 1:
            raise AuditExportBundlePreconditionError("bundle must contain exactly one reserved audit manifest")
        manifest_entry = manifest_entries[0]
        if manifest_entry.content_hash != self.manifest_content_hash or manifest_entry.size_bytes != self.manifest_size_bytes:
            raise AuditExportBundlePreconditionError("reserved audit manifest entry is divergent")
        if self.bundle_size_bytes != sum(entry.size_bytes for entry in self.files):
            raise AuditExportBundlePreconditionError("bundle size does not equal the exact file-size sum")
        if self.bundle_hash != _bundle_hash(self.files):
            raise AuditExportBundlePreconditionError("bundle hash does not bind the canonical file manifest")

    def as_mapping(self) -> dict[str, object]:
        return {
            "bundle_hash": self.bundle_hash,
            "bundle_size_bytes": self.bundle_size_bytes,
            "files": [entry.as_mapping() for entry in self.files],
            "manifest_content_hash": self.manifest_content_hash,
            "manifest_content_ref": self.manifest_content_ref,
            "manifest_size_bytes": self.manifest_size_bytes,
            "schema": BUNDLE_EVIDENCE_SCHEMA,
            "snapshot_id": self.snapshot_id,
            "staging_path": self.staging_path,
            "target_path": self.target_path,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> BundlePlanEvidence:
        fields = {
            "bundle_hash",
            "bundle_size_bytes",
            "files",
            "manifest_content_hash",
            "manifest_content_ref",
            "manifest_size_bytes",
            "schema",
            "snapshot_id",
            "staging_path",
            "target_path",
        }
        mapping = _closed_mapping(value, fields, "bundle plan evidence")
        if mapping["schema"] != BUNDLE_EVIDENCE_SCHEMA:
            raise AuditExportBundlePreconditionError("bundle plan evidence schema is divergent")
        raw_files = mapping["files"]
        if type(raw_files) is not list:
            raise AuditExportBundlePreconditionError("bundle files must be an ordered sequence")
        files = tuple(BundleFileEntry.from_mapping(entry) for entry in raw_files)
        return cls(
            target_path=_exact_string(mapping["target_path"], "target_path"),
            staging_path=_exact_string(mapping["staging_path"], "staging_path"),
            snapshot_id=_exact_string(mapping["snapshot_id"], "snapshot_id"),
            manifest_content_ref=_exact_string(mapping["manifest_content_ref"], "manifest_content_ref"),
            manifest_content_hash=_exact_string(mapping["manifest_content_hash"], "manifest_content_hash"),
            manifest_size_bytes=_non_negative_int(mapping["manifest_size_bytes"], "manifest_size_bytes"),
            bundle_hash=_exact_string(mapping["bundle_hash"], "bundle_hash"),
            bundle_size_bytes=_non_negative_int(mapping["bundle_size_bytes"], "bundle_size_bytes"),
            files=files,
        )


@dataclass(slots=True)
class _RecordSpool:
    relative_path: str
    stream: IO[str]
    fieldnames: set[str]


def _closed_mapping(value: object, fields: set[str], label: str) -> Mapping[str, object]:
    # Plan evidence arrives deep-frozen from the durable effect store and as
    # plain containers from as_mapping(); thaw once so the closed-shape checks
    # compare exact types over a single representation.
    thawed = deep_thaw(value)
    if type(thawed) is not dict or set(thawed) != fields:
        raise AuditExportBundlePreconditionError(f"{label} must contain the exact closed field set")
    if any(type(key) is not str for key in thawed):
        raise AuditExportBundlePreconditionError(f"{label} keys must be exact strings")
    return cast(dict[str, object], thawed)


def _exact_string(value: object, field_name: str) -> str:
    if type(value) is not str or not value:
        raise AuditExportBundlePreconditionError(f"{field_name} must be a non-empty exact string")
    return value


def _non_negative_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise AuditExportBundlePreconditionError(f"{field_name} must be a non-negative exact int")
    return value


def _validate_effect_id(effect_id: str) -> None:
    if type(effect_id) is not str or _LOWER_HEX_64.fullmatch(effect_id) is None:
        raise AuditExportBundleInputError("bundle effect_id must be a lowercase SHA-256 digest")


def _validate_relative_name(name: str) -> None:
    if type(name) is not str or not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name or Path(name).name != name:
        raise AuditExportBundlePreconditionError("bundle entries must be safe single-component relative paths")


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _staging_path(target: Path, effect_id: str) -> Path:
    return target.with_name(f".{target.name}.elspeth-{effect_id}.bundle-stage")


def _bundle_manifest(files: Sequence[BundleFileEntry]) -> dict[str, object]:
    evidence = ((entry.relative_path, entry.content_hash, entry.size_bytes) for entry in files)
    return dict(audit_export_directory_bundle_manifest(evidence))


def _bundle_hash(files: Sequence[BundleFileEntry]) -> str:
    evidence = ((entry.relative_path, entry.content_hash, entry.size_bytes) for entry in files)
    return audit_export_directory_bundle_hash(evidence)


def _plan_hash(
    *,
    effect_id: str,
    descriptor: ArtifactDescriptor,
    evidence: Mapping[str, object],
) -> str:
    return stable_hash(
        {
            "descriptor": {
                "content_hash": descriptor.content_hash,
                "path_or_uri": descriptor.path_or_uri,
                "size_bytes": descriptor.size_bytes,
            },
            "effect_id": effect_id,
            "evidence": dict(evidence),
            "input_kind": SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT.value,
            "schema": BUNDLE_EVIDENCE_SCHEMA,
        }
    )


def _assert_no_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            result = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(result.st_mode):
            raise AuditExportBundlePreflightError(f"bundle path contains symlink component: {current}")


def _target_kind(target: Path) -> str:
    try:
        result = target.lstat()
    except FileNotFoundError:
        return "absent"
    if stat.S_ISLNK(result.st_mode):
        return "symlink"
    if stat.S_ISDIR(result.st_mode):
        return "directory"
    return "other"


def inspect_audit_export_bundle(
    *,
    target_path: Path,
    request: SinkEffectInspectionRequest,
) -> SinkEffectInspection:
    """Inspect the create-only target without enumerating snapshot content."""
    _validate_effect_id(request.effect_id)
    if request.predecessor_descriptor is not None:
        raise AuditExportBundleInputError("create-only audit-export bundles do not accept predecessor artifacts")
    target = _absolute_path(target_path)
    if not target.name:
        raise AuditExportBundleInputError("bundle target must name a directory beneath an existing parent")
    _assert_no_symlink_components(target)
    reference = ArtifactDescriptor.for_file(
        path=str(target),
        content_hash=hashlib.sha256(b"").hexdigest(),
        size_bytes=0,
    ).path_or_uri
    return SinkEffectInspection(
        mode=SinkEffectInspectionMode.INSPECTED,
        reference=reference,
        evidence={
            "effect_id": request.effect_id,
            "schema": INSPECTION_SCHEMA,
            "target_kind": _target_kind(target),
            "target_path": str(target),
        },
    )


def _inspection_target(request: SinkEffectPrepareRequest, target_path: Path) -> Path:
    evidence = request.inspection.evidence
    if set(evidence) != {"effect_id", "schema", "target_kind", "target_path"}:
        raise AuditExportBundleInputError("bundle inspection evidence is not closed")
    if evidence["schema"] != INSPECTION_SCHEMA or evidence["effect_id"] != request.effect_id:
        raise AuditExportBundleInputError("bundle inspection evidence is divergent")
    target = _absolute_path(target_path)
    if evidence["target_path"] != str(target):
        raise AuditExportBundleInputError("bundle prepare target differs from inspection")
    return target


def _csv_relative_path(record_type: object, seen: dict[str, str]) -> str:
    if type(record_type) is not str or not record_type:
        raise AuditExportBundleInputError("every audit-export data record requires a non-empty record_type")
    if len(record_type.encode("utf-8")) > MAX_RECORD_TYPE_BYTES or _RECORD_TYPE.fullmatch(record_type) is None:
        raise AuditExportBundleInputError("record_type cannot form a safe bounded CSV filename")
    if record_type.casefold() in {"manifest", AUDIT_MANIFEST_NAME.casefold()}:
        raise AuditExportBundleInputError("data records cannot claim the reserved final audit manifest")
    relative_path = f"{record_type}.csv"
    _validate_relative_name(relative_path)
    if relative_path.casefold() == AUDIT_MANIFEST_NAME.casefold():
        raise AuditExportBundleInputError("generated CSV filename collides with the reserved audit manifest")
    folded_path = relative_path.casefold()
    prior: str | None = None
    if folded_path in seen:
        prior = seen[folded_path]
    if prior is not None and prior != relative_path:
        raise AuditExportBundleInputError("generated CSV filenames contain a case-fold collision")
    seen[folded_path] = relative_path
    return relative_path


def neutralize_csv_formula(value: object) -> object:
    """Prefix a spreadsheet-formula-leading string cell with a quote so it reads as text."""
    if type(value) is str and value.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def _parse_verified_records(
    effect_input: SinkEffectAuditExportSnapshotInput,
    portable_records: BinaryIO,
) -> tuple[dict[str, _RecordSpool], bytes, BinaryIO]:
    formatter = CSVFormatter()
    spools: dict[str, _RecordSpool] = {}
    seen_names: dict[str, str] = {}
    observed_records = 0
    completed = False
    try:
        for chunk in effect_input.reader.iter_verified_chunks():
            if type(chunk) is not bytes or not chunk.endswith(b"\n"):
                raise AuditExportBundleInputError("verified data chunks must contain complete newline-framed records")
            portable_records.write(chunk)
            frames = chunk.split(b"\n")
            if frames[-1] != b"":
                raise AuditExportBundleInputError("verified data chunk has a non-final record frame")
            for frame in frames[:-1]:
                if not frame:
                    raise AuditExportBundleInputError("verified data chunk contains an empty record frame")
                try:
                    value = canonical_json_loads(frame)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise AuditExportBundleInputError("verified data chunk contains invalid JSON") from exc
                if type(value) is not dict or canonical_json(value).encode("utf-8") != frame:
                    raise AuditExportBundleInputError("verified data records must be exact canonical JSON objects")
                record = cast(dict[str, object], value)
                relative_path = _csv_relative_path(record["record_type"], seen_names)
                flattened = formatter.format(record)
                safe_record = {key: neutralize_csv_formula(item) for key, item in flattened.items()}
                spool: _RecordSpool | None = None
                if relative_path in spools:
                    spool = spools[relative_path]
                if spool is None:
                    if len(spools) >= MAX_BUNDLE_FILES - 2:
                        raise AuditExportBundleInputError("CSV record types exceed the bounded bundle-file limit")
                    # The bundle owns this spool across the complete verified
                    # reader pass and closes it in the outer finally block.
                    stream = TemporaryFile("w+", encoding="utf-8", newline="\n")  # noqa: SIM115
                    spool = _RecordSpool(relative_path=relative_path, stream=stream, fieldnames=set())
                    spools[relative_path] = spool
                spool.fieldnames.update(safe_record)
                spool.stream.write(canonical_json(safe_record))
                spool.stream.write("\n")
                observed_records += 1
        if observed_records != effect_input.record_count:
            raise AuditExportBundleInputError("CSV bundle observed record count differs from the registered snapshot")
        if not spools:
            raise AuditExportBundleInputError("CSV audit export requires at least one data record type")
        manifest_bytes = effect_input.reader.read_verified_signed_manifest()
        if manifest_bytes.endswith(b"\n"):
            raise AuditExportBundleInputError("final audit manifest must not carry a trailing newline")
        try:
            manifest = canonical_json_loads(manifest_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuditExportBundleInputError("final audit manifest is not valid JSON") from exc
        if (
            type(manifest) is not dict
            or manifest["record_type"] != "manifest"
            or manifest["schema"] != "elspeth.audit-export-manifest.v2"
            or canonical_json(manifest).encode("utf-8") != manifest_bytes
        ):
            raise AuditExportBundleInputError("final audit manifest is non-final or non-canonical")
        portable_records.write(manifest_bytes)
        portable_records.flush()
        portable_records.seek(0)
        completed = True
        return spools, manifest_bytes, portable_records
    finally:
        if not completed:
            for spool in spools.values():
                spool.stream.close()


def _open_owned_output(directory_fd: int, name: str, owned_names: list[str]) -> int:
    _validate_relative_name(name)
    descriptor = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
    owned_names.append(name)
    completed = False
    try:
        os.fchmod(descriptor, 0o600)
        completed = True
        return descriptor
    finally:
        if not completed:
            os.close(descriptor)


def _hash_regular_file_at(directory_fd: int, name: str, expected_identity: os.stat_result) -> tuple[str, int]:
    descriptor = os.open(name, _regular_file_read_flags(), dir_fd=directory_fd)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_dev != expected_identity.st_dev or before.st_ino != expected_identity.st_ino:
            raise AuditExportBundlePreconditionError("bundle output changed identity before hashing")
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, _COPY_CHUNK_BYTES):
            digest.update(chunk)
        after = os.fstat(descriptor)
        observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or observed.st_dev != after.st_dev
            or observed.st_ino != after.st_ino
        ):
            raise AuditExportBundlePreconditionError("bundle output changed while it was hashed")
        return digest.hexdigest(), after.st_size
    finally:
        os.close(descriptor)


@dataclass(slots=True)
class _BundleStorageAdmission:
    target: Path
    retained_bytes: int
    written_bytes: int = 0

    def admit(self, size_bytes: int) -> None:
        total = self.written_bytes + size_bytes
        _admit_local_file_storage(self.target, size_bytes=self.retained_bytes + total)
        self.written_bytes = total


@dataclass(slots=True)
class _AdmittedCSVOutput:
    stream: IO[str]
    storage: _BundleStorageAdmission

    def write(self, text: str) -> int:
        self.storage.admit(len(text.encode("utf-8")))
        return self.stream.write(text)


def _write_csv_file_at(
    directory_fd: int,
    name: str,
    spool: _RecordSpool,
    owned_names: list[str],
    storage: _BundleStorageAdmission,
) -> BundleFileEntry:
    descriptor = _open_owned_output(directory_fd, name, owned_names)
    with close_on_error(descriptor):
        identity = os.fstat(descriptor)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as text:
        writer = csv.DictWriter(_AdmittedCSVOutput(text, storage), fieldnames=sorted(spool.fieldnames), lineterminator="\r\n")
        writer.writeheader()
        spool.stream.seek(0)
        for line in spool.stream:
            value = canonical_json_loads(line)
            if type(value) is not dict:
                raise AuditExportBundlePreconditionError("CSV private spool contains a non-object record")
            writer.writerow(value)
        text.flush()
        os.fsync(text.fileno())
    content_hash, size_bytes = _hash_regular_file_at(directory_fd, name, identity)
    return BundleFileEntry(name, content_hash, size_bytes)


def _write_exact_file_at(
    directory_fd: int,
    name: str,
    content: bytes,
    owned_names: list[str],
    storage: _BundleStorageAdmission,
) -> BundleFileEntry:
    descriptor = _open_owned_output(directory_fd, name, owned_names)
    with close_on_error(descriptor):
        identity = os.fstat(descriptor)
    with os.fdopen(descriptor, "wb") as stream:
        storage.admit(len(content))
        written = stream.write(content)
        if written != len(content):
            raise AuditExportBundlePreconditionError("bundle output accepted a partial write")
        stream.flush()
        os.fsync(stream.fileno())
    content_hash, size_bytes = _hash_regular_file_at(directory_fd, name, identity)
    return BundleFileEntry(name, content_hash, size_bytes)


def _write_spooled_file_at(
    directory_fd: int,
    name: str,
    source: BinaryIO,
    owned_names: list[str],
    storage: _BundleStorageAdmission,
) -> BundleFileEntry:
    descriptor = _open_owned_output(directory_fd, name, owned_names)
    with close_on_error(descriptor):
        identity = os.fstat(descriptor)
        source.seek(0)
    with os.fdopen(descriptor, "wb") as stream:
        while content := source.read(_COPY_CHUNK_BYTES):
            storage.admit(len(content))
            written = stream.write(content)
            if written != len(content):
                raise AuditExportBundlePreconditionError("bundle output accepted a partial write")
        stream.flush()
        os.fsync(stream.fileno())
    content_hash, size_bytes = _hash_regular_file_at(directory_fd, name, identity)
    return BundleFileEntry(name, content_hash, size_bytes)


def _directory_read_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _regular_file_read_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW


def _require_secure_open_flags() -> None:
    try:
        _directory_read_flags()
        _regular_file_read_flags()
    except AttributeError as exc:
        raise AuditExportBundlePreflightError("CSV audit-export bundles require os.O_DIRECTORY and os.O_NOFOLLOW") from exc


@dataclass(slots=True)
class _PinnedBundleParent:
    """Directory capability pinned beneath its immediate no-follow parent."""

    path: Path
    descriptor: int
    anchor_descriptor: int
    entry_name: str
    identity: os.stat_result

    def close(self) -> None:
        os.close(self.descriptor)
        os.close(self.anchor_descriptor)

    def is_still_bound(self) -> bool:
        try:
            observed = os.stat(self.entry_name, dir_fd=self.anchor_descriptor, follow_symlinks=False)
        except OSError as exc:
            if not _names_another_entry(exc):
                raise
            return False
        return stat.S_ISDIR(observed.st_mode) and observed.st_dev == self.identity.st_dev and observed.st_ino == self.identity.st_ino


def _open_pinned_bundle_parent(target: Path) -> _PinnedBundleParent:
    """Open every parent component with ``O_NOFOLLOW`` and retain its anchor."""
    parent = target.parent
    if not parent.is_absolute():
        raise AuditExportBundlePreconditionError("bundle target parent must be absolute")
    flags = _directory_read_flags()
    current = os.open(parent.anchor, flags)
    parts = parent.parts[1:]
    if not parts:
        anchor = os.dup(current)
        identity = os.fstat(current)
        return _PinnedBundleParent(parent, current, anchor, ".", identity)
    completed = False
    try:
        for index, part in enumerate(parts):
            child = os.open(part, flags, dir_fd=current)
            if index == len(parts) - 1:
                child_completed = False
                try:
                    identity = os.fstat(child)
                    completed = True
                    child_completed = True
                    return _PinnedBundleParent(parent, child, current, part, identity)
                finally:
                    if not child_completed:
                        os.close(child)
            os.close(current)
            current = child
        raise AssertionError("absolute bundle parent traversal must terminate")
    finally:
        if not completed:
            os.close(current)


def _names_another_entry(error: OSError) -> bool:
    """The name was looked up and is absent or something else; any other error is no answer."""
    return error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


def _directory_fd_matches(directory_fd: int, files: Sequence[BundleFileEntry]) -> bool:
    names = os.listdir(directory_fd)
    expected_names = {entry.relative_path for entry in files}
    if set(names) != expected_names or len(names) != len(expected_names):
        return False
    if len({name.casefold() for name in names}) != len(names):
        return False
    for entry in files:
        file_flags = _regular_file_read_flags()
        try:
            descriptor = os.open(entry.relative_path, file_flags, dir_fd=directory_fd)
        except OSError as exc:
            if not _names_another_entry(exc):
                raise
            return False
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_size != entry.size_bytes:
                return False
            digest = hashlib.sha256()
            while chunk := os.read(descriptor, _COPY_CHUNK_BYTES):
                digest.update(chunk)
            after = os.fstat(descriptor)
            if (
                before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or digest.hexdigest() != entry.content_hash
            ):
                return False
        finally:
            os.close(descriptor)
    return True


def _tree_matches_at(parent_fd: int, name: str, files: Sequence[BundleFileEntry]) -> bool:
    flags = _directory_read_flags()
    try:
        directory_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if not _names_another_entry(exc):
            raise
        return False
    try:
        return _directory_fd_matches(directory_fd, files)
    finally:
        os.close(directory_fd)


def _target_kind_at(parent_fd: int, name: str) -> str:
    try:
        result = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    if stat.S_ISLNK(result.st_mode):
        return "symlink"
    if stat.S_ISDIR(result.st_mode):
        return "directory"
    return "other"


def _remove_exact_tree_at(parent_fd: int, name: str, files: Sequence[BundleFileEntry]) -> bool:
    flags = _directory_read_flags()
    try:
        directory_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError:
        return False
    try:
        identity = os.fstat(directory_fd)
        if not _directory_fd_matches(directory_fd, files):
            return False
        for entry in files:
            os.unlink(entry.relative_path, dir_fd=directory_fd)
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if observed.st_dev != identity.st_dev or observed.st_ino != identity.st_ino:
            return False
    except OSError:
        return False
    finally:
        os.close(directory_fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except OSError:
        return False
    return True


def _fsync_tree_at(parent_fd: int, name: str, files: Sequence[BundleFileEntry]) -> bool:
    flags = _directory_read_flags()
    try:
        directory_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError:
        return False
    try:
        if not _directory_fd_matches(directory_fd, files):
            return False
        os.fsync(directory_fd)
        return True
    finally:
        os.close(directory_fd)


def _create_private_building_tree_at(parent_fd: int, target_name: str, effect_id: str) -> tuple[str, int]:
    prefix = f".{target_name}.elspeth-{effect_id}.building-"
    for _attempt in range(16):
        name = f"{prefix}{uuid4().hex}"
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        descriptor = os.open(name, _directory_read_flags(), dir_fd=parent_fd)
        completed = False
        try:
            # Liveness proof for the stale-scratch sweep: the exclusive flock is
            # held on this descriptor until prepare closes it (or the process
            # dies), so a sweep never deletes a tree whose prepare is running.
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.fchmod(descriptor, 0o700)
            identity = os.fstat(descriptor)
            observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if observed.st_dev != identity.st_dev or observed.st_ino != identity.st_ino:
                raise AuditExportBundlePreconditionError("private bundle building directory changed during creation")
            completed = True
            return name, descriptor
        finally:
            if not completed:
                os.close(descriptor)
                with suppress(OSError):
                    os.rmdir(name, dir_fd=parent_fd)
    raise AuditExportBundlePreconditionError("could not allocate a unique private bundle building directory")


def _remove_owned_building_tree_at(
    parent_fd: int,
    name: str,
    directory_fd: int,
    owned_names: Sequence[str],
) -> bool:
    expected_names = set(owned_names)
    try:
        identity = os.fstat(directory_fd)
        names = os.listdir(directory_fd)
        if set(names) != expected_names or len(names) != len(expected_names):
            return False
        for child_name in names:
            os.unlink(child_name, dir_fd=directory_fd)
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if observed.st_dev != identity.st_dev or observed.st_ino != identity.st_ino:
            return False
        os.rmdir(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except OSError:
        return False
    return True


def _before_prepare_install(_building: Path, _staging: Path) -> None:
    """Race-test seam after building fsync and before effect-stage install."""


def _prepare_audit_export_bundle_with_portable_records(
    *,
    target_path: Path,
    request: SinkEffectPrepareRequest,
    portable_records: BinaryIO,
) -> SinkEffectPlan:
    """Build a CSV directory while the caller owns the portable-record spool."""
    _validate_effect_id(request.effect_id)
    if type(request.effect_input) is not SinkEffectAuditExportSnapshotInput:
        raise TypeError("CSV audit-export bundle requires exact audit snapshot input")
    effect_input = request.effect_input
    if effect_input.export_format is not AuditExportFormat.CSV:
        raise AuditExportBundleInputError("CSV directory bundle requires a CSV audit snapshot")
    target = _inspection_target(request, target_path)
    _assert_no_symlink_components(target)
    staging = _staging_path(target, request.effect_id)
    try:
        parent = _open_pinned_bundle_parent(target)
    except OSError as exc:
        raise AuditExportBundlePreflightError("bundle target parent must already exist without symlink components") from exc
    building_name = ""
    building_descriptor = -1
    spools: dict[str, _RecordSpool] = {}
    installed = False
    building_removed = False
    written_names: list[str] = []
    files: tuple[BundleFileEntry, ...] = ()
    completed = False
    try:
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed before preparation")
        retained_bytes = local_file_storage_bytes(target)
        _admit_local_file_storage(target, size_bytes=retained_bytes)
        storage = _BundleStorageAdmission(target, retained_bytes)
        building_name, building_descriptor = _create_private_building_tree_at(
            parent.descriptor,
            target.name,
            request.effect_id,
        )
        building = target.parent / building_name
        spools, manifest_bytes, portable_records = _parse_verified_records(effect_input, portable_records)
        entries: list[BundleFileEntry] = []
        for relative_path in sorted(spools):
            entries.append(_write_csv_file_at(building_descriptor, relative_path, spools[relative_path], written_names, storage))
        manifest_entry = _write_exact_file_at(
            building_descriptor,
            AUDIT_MANIFEST_NAME,
            manifest_bytes,
            written_names,
            storage,
        )
        if (
            manifest_entry.content_hash != effect_input.signed_manifest.content_hash
            or manifest_entry.size_bytes != effect_input.signed_manifest.size_bytes
        ):
            raise AuditExportBundleInputError("written final manifest differs from its registered descriptor")
        entries.append(manifest_entry)
        entries.append(
            _write_spooled_file_at(
                building_descriptor,
                AUDIT_RECORDS_NAME,
                portable_records,
                written_names,
                storage,
            )
        )
        files = tuple(sorted(entries, key=lambda entry: entry.relative_path))
        os.fsync(building_descriptor)
        _before_prepare_install(building, staging)
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed before staging install")
        try:
            _rename_noreplace_at(parent.descriptor, building_name, staging.name)
            installed = True
        except OSError as exc:
            if exc.errno != errno.EEXIST or not _tree_matches_at(parent.descriptor, staging.name, files):
                raise AuditExportBundlePreconditionError("effect-addressed staging directory is divergent") from exc
            building_removed = _remove_owned_building_tree_at(
                parent.descriptor,
                building_name,
                building_descriptor,
                written_names,
            )
            if not building_removed:
                raise AuditExportBundlePreconditionError("private bundle building directory could not be removed") from exc
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed during staging install")
        if not _tree_matches_at(parent.descriptor, staging.name, files):
            raise AuditExportBundlePreconditionError("installed staging tree changed before plan durability")
        os.fsync(parent.descriptor)

        bundle_size = sum(entry.size_bytes for entry in files)
        bundle_hash = _bundle_hash(files)
        evidence_value = BundlePlanEvidence(
            target_path=str(target),
            staging_path=str(staging),
            snapshot_id=effect_input.snapshot_id,
            manifest_content_ref=effect_input.signed_manifest.content_ref,
            manifest_content_hash=effect_input.signed_manifest.content_hash,
            manifest_size_bytes=effect_input.signed_manifest.size_bytes,
            bundle_hash=bundle_hash,
            bundle_size_bytes=bundle_size,
            files=files,
        )
        evidence = evidence_value.as_mapping()
        descriptor = ArtifactDescriptor.for_file(path=str(target), content_hash=bundle_hash, size_bytes=bundle_size)
        plan = SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT,
            descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED,
            inspection_mode=request.inspection.mode,
            target=descriptor.path_or_uri,
            plan_hash=_plan_hash(effect_id=request.effect_id, descriptor=descriptor, evidence=evidence),
            payload_hash=bundle_hash,
            expected_descriptor=descriptor,
            safe_evidence=evidence,
        )
        completed = True
        return plan
    finally:
        if not completed:
            if installed and files:
                _remove_exact_tree_at(parent.descriptor, staging.name, files)
            elif building_descriptor >= 0 and building_name and not building_removed:
                _remove_owned_building_tree_at(
                    parent.descriptor,
                    building_name,
                    building_descriptor,
                    written_names,
                )
        if building_descriptor >= 0:
            os.close(building_descriptor)
        for spool in spools.values():
            spool.stream.close()
        parent.close()
        _admit_local_file_storage(target)


def prepare_audit_export_bundle(
    *,
    target_path: Path,
    request: SinkEffectPrepareRequest,
) -> SinkEffectPlan:
    """Build and fsync one exact private CSV directory bundle."""

    with TemporaryFile("w+b") as portable_records:
        return _prepare_audit_export_bundle_with_portable_records(
            target_path=target_path,
            request=request,
            portable_records=portable_records,
        )


def _parse_plan(plan: SinkEffectPlan) -> tuple[BundlePlanEvidence, Path, Path, ArtifactDescriptor]:
    if (
        plan.input_kind is not SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT
        or plan.descriptor_mode is not SinkEffectDescriptorMode.PRECOMPUTED
        or plan.expected_descriptor is None
    ):
        raise AuditExportBundlePreconditionError("bundle plan requires a precomputed audit-export descriptor")
    evidence = BundlePlanEvidence.from_mapping(plan.safe_evidence)
    target = _absolute_path(Path(evidence.target_path))
    staging = _absolute_path(Path(evidence.staging_path))
    if staging != _staging_path(target, plan.effect_id) or staging.parent != target.parent:
        raise AuditExportBundlePreconditionError("bundle staging path is not an effect-addressed target sibling")
    descriptor = ArtifactDescriptor.for_file(
        path=str(target),
        content_hash=evidence.bundle_hash,
        size_bytes=evidence.bundle_size_bytes,
    )
    if (
        plan.target != descriptor.path_or_uri
        or plan.expected_descriptor != descriptor
        or plan.payload_hash != evidence.bundle_hash
        or plan.plan_hash != _plan_hash(effect_id=plan.effect_id, descriptor=descriptor, evidence=evidence.as_mapping())
    ):
        raise AuditExportBundlePreconditionError("bundle plan hash or descriptor is divergent")
    return evidence, target, staging, descriptor


def _commit_result(descriptor: ArtifactDescriptor, publication: str) -> SinkEffectCommitResult:
    return SinkEffectCommitResult(
        descriptor=descriptor,
        evidence={"publication": publication},
        accepted_ordinals=(),
        diverted_ordinals=(),
    )


def _before_rename(_staging: Path, _target: Path) -> None:
    """Crash-test seam before the observable create-only rename."""


def _after_rename_before_bundle_fsync(_target: Path) -> None:
    """Crash-test seam after rename and before published-directory fsync."""


def _after_bundle_fsync_before_parent_fsync(_target: Path) -> None:
    """Crash-test seam after bundle fsync and before parent fsync."""


def _after_parent_fsync_before_return(_target: Path) -> None:
    """Crash-test seam after all durability barriers and before return."""


def commit_audit_export_bundle(plan: SinkEffectPlan) -> SinkEffectCommitResult:
    """Publish the staged bundle once, or converge on an exact existing tree."""
    evidence, target, staging, descriptor = _parse_plan(plan)
    parent = _open_pinned_bundle_parent(target)
    try:
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed before commit")
        if _tree_matches_at(parent.descriptor, target.name, evidence.files):
            if _target_kind_at(parent.descriptor, staging.name) != "absent" and not _remove_exact_tree_at(
                parent.descriptor, staging.name, evidence.files
            ):
                raise AuditExportBundlePreconditionError("exact target has a divergent leftover staging path")
            if not parent.is_still_bound():
                raise AuditExportBundlePreconditionError("bundle target parent changed during reconciliation")
            return _commit_result(descriptor, "reconciled_exact_existing")
        if _target_kind_at(parent.descriptor, target.name) != "absent":
            raise AuditExportBundleCollisionError("create-only bundle target exists with divergent content")
        if not _tree_matches_at(parent.descriptor, staging.name, evidence.files):
            raise AuditExportBundlePreconditionError("private bundle staging tree is absent or divergent")
        _before_rename(staging, target)
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed before publication")
        try:
            _rename_noreplace_at(parent.descriptor, staging.name, target.name)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise
            if not _tree_matches_at(parent.descriptor, target.name, evidence.files):
                raise AuditExportBundleCollisionError("rename collision target is not the exact planned bundle") from exc
            if _target_kind_at(parent.descriptor, staging.name) != "absent" and not _remove_exact_tree_at(
                parent.descriptor, staging.name, evidence.files
            ):
                raise AuditExportBundlePreconditionError("rename collision left divergent staging content") from exc
            if not parent.is_still_bound():
                raise AuditExportBundlePreconditionError("bundle target parent changed during collision reconciliation") from exc
            return _commit_result(descriptor, "reconciled_exact_existing")
        _after_rename_before_bundle_fsync(target)
        if not _fsync_tree_at(parent.descriptor, target.name, evidence.files):
            raise AuditExportBundlePreconditionError("published bundle changed before directory fsync")
        _after_bundle_fsync_before_parent_fsync(target)
        os.fsync(parent.descriptor)
        _after_parent_fsync_before_return(target)
        if not parent.is_still_bound():
            raise AuditExportBundlePreconditionError("bundle target parent changed during publication")
        if not _tree_matches_at(parent.descriptor, target.name, evidence.files):
            raise AuditExportBundlePreconditionError("published bundle changed before commit returned")
        return _commit_result(descriptor, "rename_noreplace")
    finally:
        parent.close()
        _admit_local_file_storage(target)


def reconcile_audit_export_bundle(plan: SinkEffectPlan, *, plugin_name: str) -> SinkEffectReconcileResult:
    """Classify the target using the closed exact/not-applied/unknown set.

    A folder that is missing or cannot be read says nothing about the write, so
    it raises ``SinkEffectTargetUnavailableError``.
    """
    evidence, target, staging, descriptor = _parse_plan(plan)
    try:
        parent = _open_pinned_bundle_parent(target)
        try:
            if not parent.is_still_bound():
                return SinkEffectReconcileResult.unknown(evidence={"reason": "parent_replaced"})
            if _tree_matches_at(parent.descriptor, target.name, evidence.files):
                if not parent.is_still_bound():
                    return SinkEffectReconcileResult.unknown(evidence={"reason": "parent_replaced"})
                return SinkEffectReconcileResult.applied(descriptor, evidence={"publication": "exact_tree"})
            target_kind = _target_kind_at(parent.descriptor, target.name)
            if target_kind == "absent" and _tree_matches_at(parent.descriptor, staging.name, evidence.files):
                if not parent.is_still_bound():
                    return SinkEffectReconcileResult.unknown(evidence={"reason": "parent_replaced"})
                return SinkEffectReconcileResult.not_applied(evidence={"staging": "exact", "target": "absent"})
            # Record the MEASURED staging state: a tree is called divergent
            # only when it was compared against the plan (target absent).
            staging_kind = _target_kind_at(parent.descriptor, staging.name)
            staging_state = "divergent" if staging_kind == "directory" and target_kind == "absent" else staging_kind
            return SinkEffectReconcileResult.unknown(evidence={"staging": staging_state, "target": target_kind})
        finally:
            parent.close()
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            return SinkEffectReconcileResult.unknown(evidence={"reason": type(exc).__name__})
        raise SinkEffectTargetUnavailableError(plugin_name, exc) from exc


_LIBC = ctypes.CDLL(None, use_errno=True)


def _rename_noreplace(source: Path, destination: Path) -> None:
    try:
        renameat2 = _LIBC.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "libc does not expose renameat2") from exc
    result = renameat2(
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(source)),
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(destination)),
        ctypes.c_uint(_RENAME_NOREPLACE),
    )
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), str(destination))


def _rename_noreplace_at(parent_fd: int, source_name: str, destination_name: str) -> None:
    try:
        renameat2 = _LIBC.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "libc does not expose renameat2") from exc
    result = renameat2(
        ctypes.c_int(parent_fd),
        ctypes.c_char_p(os.fsencode(source_name)),
        ctypes.c_int(parent_fd),
        ctypes.c_char_p(os.fsencode(destination_name)),
        ctypes.c_uint(_RENAME_NOREPLACE),
    )
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), destination_name)


def _statfs_type(path: Path) -> int:
    try:
        statfs = _LIBC.statfs
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "libc does not expose statfs") from exc
    buffer = ctypes.create_string_buffer(512)
    result = statfs(ctypes.c_char_p(os.fsencode(path)), ctypes.byref(buffer))
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), str(path))
    return ctypes.c_long.from_buffer(buffer).value & 0xFFFFFFFFFFFFFFFF


def _device_id(path: Path) -> int:
    return path.stat().st_dev


def _fsync_regular_file(path: Path) -> None:
    flags = _regular_file_read_flags()
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "fsync probe path is not a regular file", str(path))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    flags = _directory_read_flags()
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(errno.ENOTDIR, "fsync path is not a directory", str(path))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _before_stale_scratch_remove(_parent: Path, _candidate_name: str) -> None:
    """Race-test seam after anchored classification and before deletion."""


def _remove_scratch_path_at(parent_fd: int, name: str) -> bool:
    try:
        result = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(result.st_mode) or not stat.S_ISDIR(result.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            return False
        return True

    try:
        directory_fd = os.open(name, _directory_read_flags(), dir_fd=parent_fd)
    except OSError:
        return False
    try:
        # A live prepare holds an exclusive flock on its building tree; an old
        # mtime alone does not prove the tree was abandoned. A held lock raises
        # BlockingIOError (an OSError), which skips the entry below.
        fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = os.fstat(directory_fd)
        child_names = os.listdir(directory_fd)
        for child_name in child_names:
            child = os.stat(child_name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISDIR(child.st_mode):
                return False
        for child_name in child_names:
            os.unlink(child_name, dir_fd=directory_fd)
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if observed.st_dev != identity.st_dev or observed.st_ino != identity.st_ino:
            return False
        os.rmdir(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except OSError:
        return False
    finally:
        os.close(directory_fd)
    return True


def cleanup_stale_audit_export_bundle_scratch(
    parent: Path,
    *,
    now: float | None = None,
    older_than_seconds: float = _PROBE_STALE_SECONDS,
    max_entries: int = _PROBE_CLEANUP_LIMIT,
) -> int:
    """Bound cleanup of old private probe and crashed-prepare building names.

    Building trees are pre-staging scratch: prepare removes them in-process,
    so one only survives a hard crash and is never credited by recovery.
    A building tree whose prepare is still running is skipped whatever its
    mtime: prepare holds an exclusive flock on it for its whole lifetime.
    Never scans outside parent.
    """
    if older_than_seconds < 0 or type(max_entries) is not int or max_entries < 0:
        raise ValueError("stale scratch cleanup bounds must be non-negative")
    current_time = time.time()
    if now is not None:
        current_time = now
    removed = 0
    absolute_parent = _absolute_path(parent)
    # Pin and enumeration failures PROPAGATE. Converting them to 0 made an
    # unreadable bundle parent indistinguishable from a clean sweep that found
    # nothing; the caller decides what an unusable parent means
    # (preflight_audit_export_bundle converts the raise into its typed
    # preflight failure before any probe is created).
    pinned = _open_pinned_bundle_parent(absolute_parent / ".elspeth-scratch-cleanup-anchor")
    try:
        names = sorted(os.listdir(pinned.descriptor))
        for name in names:
            if removed >= max_entries:
                break
            if not name.startswith(_PROBE_PREFIX) and not fnmatchcase(name, _BUILDING_GLOB):
                continue
            try:
                observed = os.stat(name, dir_fd=pinned.descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if current_time - observed.st_mtime < older_than_seconds:
                continue
            _before_stale_scratch_remove(absolute_parent, name)
            if _remove_scratch_path_at(pinned.descriptor, name):
                removed += 1
        return removed
    finally:
        pinned.close()


def preflight_audit_export_bundle(target_path: Path) -> AuditExportBundlePreflight:
    """Exercise the exact Linux/filesystem durability primitive before reservation."""
    if sys.platform != "linux":
        raise AuditExportBundlePreflightError("CSV audit-export bundles require Linux renameat2 semantics")
    _require_secure_open_flags()
    target = _absolute_path(target_path)
    if not target.name:
        raise AuditExportBundlePreflightError("bundle target must name a child directory")
    _assert_no_symlink_components(target)
    parent = target.parent
    if not parent.is_dir():
        raise AuditExportBundlePreflightError("bundle target parent must already exist")
    try:
        filesystem_magic = _statfs_type(parent)
    except OSError as exc:
        raise AuditExportBundlePreflightError("bundle filesystem statfs probe failed") from exc
    if filesystem_magic not in SUPPORTED_LOCAL_FILESYSTEM_MAGIC:
        raise AuditExportBundlePreflightError(f"bundle filesystem 0x{filesystem_magic:x} is not in the local allowlist")
    # The publish rename (staging -> target) is only atomic within one device,
    # so compare the parent the staging layout actually uses, not the target
    # parent with itself.
    staging_parent = _staging_path(target, "preflight").parent
    try:
        target_parent_device = _device_id(parent)
        staging_parent_device = _device_id(staging_parent)
    except OSError as exc:
        raise AuditExportBundlePreflightError("bundle parent device identity is unavailable") from exc
    if target_parent_device != staging_parent_device:
        raise AuditExportBundlePreflightError("bundle staging and target parents must be on the same device")

    try:
        cleanup_stale_audit_export_bundle_scratch(parent)
    except OSError as exc:
        raise AuditExportBundlePreflightError("stale-scratch cleanup could not pin or enumerate the bundle parent") from exc
    token = f"{time.time_ns()}-{os.getpid()}-{uuid4().hex}"
    source = parent / f"{_PROBE_PREFIX}{token}-source"
    destination = parent / f"{_PROBE_PREFIX}{token}-destination"
    collision_source = parent / f"{_PROBE_PREFIX}{token}-collision-source"
    collision_destination = parent / f"{_PROBE_PREFIX}{token}-collision-destination"
    paths = (source, destination, collision_source, collision_destination)
    probe_cleanup_failures: list[str] = []
    try:
        source.mkdir(mode=0o700)
        probe_file = source / "probe"
        probe_descriptor = os.open(
            probe_file,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            os.fchmod(probe_descriptor, 0o600)
            probe_bytes = b"elspeth-bundle-probe-v1"
            if os.write(probe_descriptor, probe_bytes) != len(probe_bytes):
                raise OSError(errno.EIO, "bundle probe accepted a partial write")
        finally:
            os.close(probe_descriptor)
        _fsync_regular_file(probe_file)
        _fsync_directory(source)
        try:
            _rename_noreplace(source, destination)
        except OSError as exc:
            if exc.errno == errno.ENOSYS:
                raise AuditExportBundlePreflightError("Linux renameat2(RENAME_NOREPLACE) is unavailable") from exc
            raise AuditExportBundlePreflightError("renameat2 create-only probe failed") from exc
        _fsync_directory(destination)
        _fsync_directory(parent)

        collision_source.mkdir(mode=0o700)
        collision_destination.mkdir(mode=0o700)
        try:
            _rename_noreplace(collision_source, collision_destination)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                if exc.errno == errno.ENOSYS:
                    raise AuditExportBundlePreflightError("Linux renameat2(RENAME_NOREPLACE) is unavailable") from exc
                raise AuditExportBundlePreflightError("renameat2 forced-EEXIST probe failed") from exc
        else:
            raise AuditExportBundlePreflightError("renameat2 replaced an existing probe directory")
        if not collision_source.is_dir() or not collision_destination.is_dir():
            raise AuditExportBundlePreflightError("renameat2 EEXIST probe changed a collision directory")
    except AuditExportBundlePreflightError:
        raise
    except OSError as exc:
        raise AuditExportBundlePreflightError("bundle regular-file/directory/parent fsync probe failed") from exc
    finally:
        for path in paths:
            try:
                pinned = _open_pinned_bundle_parent(path)
                try:
                    # False also means "already absent" (e.g. ``source`` after
                    # the rename), so only a probe still present after the
                    # removal attempt is a cleanup failure.
                    if not _remove_scratch_path_at(pinned.descriptor, path.name):
                        remaining = _target_kind_at(pinned.descriptor, path.name)
                        if remaining != "absent":
                            probe_cleanup_failures.append(f"{path.name}: {remaining} could not be removed")
                finally:
                    pinned.close()
            except OSError as cleanup_exc:
                # Recorded, then surfaced as the function's own failure below.
                # When a probe failure is already propagating out of the try it
                # stays primary; a preflight that cannot even pin the parent it
                # just probed, or measure what it left, has failed either way.
                probe_cleanup_failures.append(f"{path.name}: {type(cleanup_exc).__name__}: {cleanup_exc}")
    if probe_cleanup_failures:
        raise AuditExportBundlePreflightError(
            "bundle preflight probes succeeded but probe cleanup failed: " + "; ".join(probe_cleanup_failures)
        )
    return AuditExportBundlePreflight(
        target_path=str(target),
        filesystem_magic=filesystem_magic,
        device_id=target_parent_device,
    )


__all__ = [
    "AUDIT_MANIFEST_NAME",
    "AUDIT_RECORDS_NAME",
    "BUNDLE_MANIFEST_SCHEMA",
    "SUPPORTED_LOCAL_FILESYSTEM_MAGIC",
    "AuditExportBundleCollisionError",
    "AuditExportBundleError",
    "AuditExportBundleInputError",
    "AuditExportBundlePreconditionError",
    "AuditExportBundlePreflight",
    "AuditExportBundlePreflightError",
    "BundleFileEntry",
    "BundlePlanEvidence",
    "cleanup_stale_audit_export_bundle_scratch",
    "commit_audit_export_bundle",
    "inspect_audit_export_bundle",
    "preflight_audit_export_bundle",
    "prepare_audit_export_bundle",
    "reconcile_audit_export_bundle",
]
