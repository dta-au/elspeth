"""Recoverable publication primitives for local-file sinks.

The durable plan records both content identity and filesystem object identity.
Content equality alone cannot prove that an atomic replacement was performed by
the planned effect: an unrelated writer can produce identical bytes on another
inode.  Reconciliation therefore treats that case as UNKNOWN.
"""

from __future__ import annotations

import errno
import fcntl
import glob
import hashlib
import logging
import os
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import IO, Final, cast
from urllib.parse import unquote, urlsplit

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPlan,
    SinkEffectReconcileResult,
    SinkEffectTargetUnavailableError,
    check_publication_wait,
)
from elspeth.core.file_queries import stat_if_present
from elspeth.plugins.sinks._diversion_attribution import DiversionAttribution, parse_diversion_attribution

DEFAULT_MAX_ROWS: Final = 10_000_000
_COPY_CHUNK_BYTES: Final = 64 * 1024
_EVIDENCE_SCHEMA: Final = "local-file-effect-plan-v1"

# Web admission is bound to session-owned directories rather than thread-local
# state: sink preparation may run in engine worker threads. CLI callers have no
# registered authority. The staging row limit applies to every caller.
_storage_admission_lock = threading.RLock()
_storage_admissions: dict[Path, Callable[[Path, int], None]] = {}


@contextmanager
def local_file_storage_admission(roots: Sequence[Path], admit: Callable[[Path, int], None]) -> Iterator[None]:
    """Bind pre-write storage admission to exact owned output directories."""
    normalized = tuple(root.resolve(strict=False) for root in roots)
    with _storage_admission_lock:
        for root in normalized:
            if any(root.is_relative_to(existing) or existing.is_relative_to(root) for existing in _storage_admissions):
                raise LocalFilePreconditionError("local output storage authority overlaps an active writer")
        for root in normalized:
            _storage_admissions[root] = admit
    try:
        yield
    finally:
        with _storage_admission_lock:
            for root in normalized:
                del _storage_admissions[root]


def local_file_storage_bytes(target: Path) -> int:
    """Measure retained target and recoverable file or flat bundle bodies."""
    name = glob.escape(target.name)
    patterns = (
        f".{name}.elspeth-*.stage",
        f"..{name}.elspeth-*.stage.*.building",
        f".{name}.elspeth-*.bundle-stage",
        f".{name}.elspeth-*.building-*",
    )
    candidates = {target}
    try:
        candidates.update(path for path in target.parent.iterdir() if any(fnmatchcase(path.name, pattern) for pattern in patterns))
    except FileNotFoundError:
        pass  # A folder that is not there yet holds nothing.
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Could not list %s (%s). The storage total is incomplete and may understate usage for the storage limit.", target.parent, exc
        )
    total = 0
    for candidate in candidates:
        try:
            result = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(result.st_mode):
            for child in candidate.iterdir():
                child_result = child.lstat()
                if not stat.S_ISREG(child_result.st_mode):
                    raise LocalFilePreconditionError("local output bundle member is not a regular file")
                total += child_result.st_size
        elif not stat.S_ISREG(result.st_mode):
            raise LocalFilePreconditionError("local output storage is not a regular file")
        else:
            total += result.st_size
    return total


def _admit_local_file_storage(target: Path, *, size_bytes: int | None = None) -> None:
    with _storage_admission_lock:
        authorities = tuple(admit for root, admit in _storage_admissions.items() if target.is_relative_to(root))
    if len(authorities) > 1:
        raise LocalFilePreconditionError("local output has ambiguous storage authority")
    if authorities:
        authorities[0](target, local_file_storage_bytes(target) if size_bytes is None else size_bytes)


class LocalFileEffectError(RuntimeError):
    """Base class for closed local publication failures."""


class LocalFileEffectLimitError(LocalFileEffectError):
    """Raised before publication when configured staging bounds are exceeded."""


class LocalFileUnsupportedIdentity(LocalFileEffectError):
    """Raised when the filesystem cannot provide a stable local file ID."""


class LocalFilePreconditionError(LocalFileEffectError):
    """Raised when the durable plan no longer matches its pre-image."""


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    exists: bool
    content_hash: str | None
    size_bytes: int | None
    file_id: str | None


@dataclass(frozen=True, slots=True)
class LocalFileEffectPlanEvidence:
    """Credential-free evidence sufficient for commit and fresh-process recovery."""

    target_path: str
    staging_path: str
    lock_path: str
    predecessor_exists: bool
    predecessor_hash: str | None
    predecessor_size: int | None
    predecessor_file_id: str | None
    predecessor_declared: bool
    staged_hash: str
    staged_size: int
    staged_file_id: str
    encoding: str
    format_name: str
    stream_sequence: int
    publication_kind: str
    accepted_ordinals: tuple[int, ...]
    diverted_ordinals: tuple[int, ...]
    diversion_attribution: tuple[DiversionAttribution, ...]

    def as_mapping(self) -> dict[str, object]:
        return {
            "accepted_ordinals": list(self.accepted_ordinals),
            "diversion_attribution": [item.as_mapping() for item in self.diversion_attribution],
            "diverted_ordinals": list(self.diverted_ordinals),
            "encoding": self.encoding,
            "format_name": self.format_name,
            "lock_path": self.lock_path,
            "predecessor_declared": self.predecessor_declared,
            "predecessor_exists": self.predecessor_exists,
            "predecessor_file_id": self.predecessor_file_id,
            "predecessor_hash": self.predecessor_hash,
            "predecessor_size": self.predecessor_size,
            "publication_kind": self.publication_kind,
            "schema": _EVIDENCE_SCHEMA,
            "staged_file_id": self.staged_file_id,
            "staged_hash": self.staged_hash,
            "staged_size": self.staged_size,
            "staging_path": self.staging_path,
            "stream_sequence": self.stream_sequence,
            "target_path": self.target_path,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> LocalFileEffectPlanEvidence:
        if value["schema"] != _EVIDENCE_SCHEMA:
            raise LocalFilePreconditionError("local-file plan evidence schema is missing or divergent")
        accepted = _exact_ordinals(value["accepted_ordinals"], "accepted_ordinals")
        diverted = _exact_ordinals(value["diverted_ordinals"], "diverted_ordinals")
        if set(accepted) & set(diverted):
            raise LocalFilePreconditionError("accepted and diverted ordinals overlap")
        try:
            diversion_attribution = parse_diversion_attribution(
                value["diversion_attribution"],
                diverted_ordinals=diverted,
            )
        except ValueError as exc:
            raise LocalFilePreconditionError(str(exc)) from exc
        return cls(
            target_path=_exact_string(value["target_path"], "target_path"),
            staging_path=_exact_string(value["staging_path"], "staging_path"),
            lock_path=_exact_string(value["lock_path"], "lock_path"),
            predecessor_exists=_exact_bool(value["predecessor_exists"], "predecessor_exists"),
            predecessor_hash=_optional_string(value["predecessor_hash"], "predecessor_hash"),
            predecessor_size=_optional_int(value["predecessor_size"], "predecessor_size"),
            predecessor_file_id=_optional_string(value["predecessor_file_id"], "predecessor_file_id"),
            predecessor_declared=_exact_bool(value["predecessor_declared"], "predecessor_declared"),
            staged_hash=_exact_string(value["staged_hash"], "staged_hash"),
            staged_size=_exact_int(value["staged_size"], "staged_size"),
            staged_file_id=_exact_string(value["staged_file_id"], "staged_file_id"),
            encoding=_exact_string(value["encoding"], "encoding"),
            format_name=_exact_string(value["format_name"], "format_name"),
            stream_sequence=_exact_int(value["stream_sequence"], "stream_sequence"),
            publication_kind=_exact_string(value["publication_kind"], "publication_kind"),
            accepted_ordinals=accepted,
            diverted_ordinals=diverted,
            diversion_attribution=diversion_attribution,
        )


def _exact_string(value: object, field_name: str) -> str:
    if type(value) is not str or not value:
        raise LocalFilePreconditionError(f"{field_name} must be a non-empty string")
    return value


def _optional_string(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _exact_string(value, field_name)


def _exact_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise LocalFilePreconditionError(f"{field_name} must be an exact bool")
    return value


def _exact_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise LocalFilePreconditionError(f"{field_name} must be a non-negative exact int")
    return value


def _optional_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    return _exact_int(value, field_name)


def _exact_ordinals(value: object, field_name: str) -> tuple[int, ...]:
    if type(value) not in {list, tuple}:
        raise LocalFilePreconditionError(f"{field_name} must be an ordered sequence")
    sequence = cast("list[object] | tuple[object, ...]", value)
    result = tuple(_exact_int(item, field_name) for item in sequence)
    if len(result) != len(set(result)) or result != tuple(sorted(result)):
        raise LocalFilePreconditionError(f"{field_name} must contain unique ascending ordinals")
    return result


def _normalize_path(path: Path) -> Path:
    return path.resolve(strict=False)


def _stable_file_id(stat_result: os.stat_result) -> str:
    """Return a stable same-filesystem object ID or fail closed."""
    if type(stat_result.st_dev) is not int or type(stat_result.st_ino) is not int:
        raise LocalFileUnsupportedIdentity("filesystem stat does not expose integer device/inode identity")
    if stat_result.st_ino <= 0:
        raise LocalFileUnsupportedIdentity("filesystem does not expose a stable non-zero inode identity")
    return f"{stat_result.st_dev:x}:{stat_result.st_ino:x}"


def _snapshot(path: Path) -> _FileSnapshot:
    try:
        before = path.stat()
    except FileNotFoundError:
        return _FileSnapshot(False, None, None, None)
    if not stat.S_ISREG(before.st_mode):
        raise LocalFilePreconditionError(f"local effect target is not a regular file: {path}")
    file_id = _stable_file_id(before)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_COPY_CHUNK_BYTES), b""):
            digest.update(chunk)
    try:
        after = path.stat()
    except FileNotFoundError as exc:
        raise LocalFilePreconditionError("file disappeared while its identity was inspected") from exc
    if _stable_file_id(after) != file_id or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
        raise LocalFilePreconditionError("file changed while its identity was inspected")
    return _FileSnapshot(True, digest.hexdigest(), after.st_size, file_id)


def _snapshot_mapping(snapshot: _FileSnapshot) -> dict[str, object]:
    return {
        "exists": snapshot.exists,
        "file_id": snapshot.file_id,
        "hash": snapshot.content_hash,
        "size": snapshot.size_bytes,
    }


def inspect_local_effect(*, target_path: Path, request: SinkEffectInspectionRequest) -> SinkEffectInspection:
    """Inspect and bind the exact pre-image without mutating the target."""
    target = _normalize_path(target_path)
    observed = _snapshot(target)
    predecessor = request.predecessor_descriptor
    if predecessor is not None:
        expected_uri = ArtifactDescriptor.for_file(
            path=str(target),
            content_hash=predecessor.content_hash,
            size_bytes=predecessor.size_bytes,
        ).path_or_uri
        if predecessor.artifact_type != "file" or predecessor.path_or_uri != expected_uri:
            raise LocalFilePreconditionError("declared predecessor does not identify the selected local target")
        if not observed.exists:
            raise LocalFilePreconditionError("declared predecessor target is absent")
        if observed.content_hash != predecessor.content_hash or observed.size_bytes != predecessor.size_bytes:
            raise LocalFilePreconditionError("declared predecessor bytes do not match the selected local target")
    return SinkEffectInspection(
        mode=SinkEffectInspectionMode.INSPECTED,
        reference=ArtifactDescriptor.for_file(
            path=str(target),
            content_hash=observed.content_hash or hashlib.sha256(b"").hexdigest(),
            size_bytes=observed.size_bytes or 0,
        ).path_or_uri,
        evidence={
            "effect_id": request.effect_id,
            "observed": _snapshot_mapping(observed),
            "predecessor_declared": predecessor is not None,
            "schema": "local-file-effect-inspection-v1",
            "target_path": str(target),
        },
    )


def target_was_present(inspection: SinkEffectInspection) -> bool:
    """Whether the inspection found a file at the target. The disk is not asked again."""
    observed = cast("Mapping[str, object]", inspection.evidence["observed"])
    return _exact_bool(observed["exists"], "observed.exists")


def predecessor_local_path(request: SinkEffectInspectionRequest) -> Path | None:
    """Recover the exact selected path from a prior local-file descriptor."""
    descriptor = request.predecessor_descriptor
    if descriptor is None:
        return None
    if descriptor.artifact_type != "file":
        raise LocalFilePreconditionError("local-file predecessor must be a file artifact")
    parsed = urlsplit(descriptor.path_or_uri)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        raise LocalFilePreconditionError("local-file predecessor must use a local file URI")
    return _normalize_path(Path(unquote(parsed.path)))


def _inspection_snapshot(inspection: SinkEffectInspection, *, effect_id: str) -> tuple[Path, _FileSnapshot, bool]:
    evidence = inspection.evidence
    if evidence["schema"] != "local-file-effect-inspection-v1":
        raise LocalFilePreconditionError("inspection evidence schema is missing or divergent")
    if evidence["effect_id"] != effect_id:
        raise LocalFilePreconditionError("inspection evidence is bound to a different effect")
    target = _normalize_path(Path(_exact_string(evidence["target_path"], "target_path")))
    observed = cast("Mapping[str, object]", evidence["observed"])
    exists = target_was_present(inspection)
    snapshot = _FileSnapshot(
        exists=exists,
        content_hash=_optional_string(observed["hash"], "observed.hash"),
        size_bytes=_optional_int(observed["size"], "observed.size"),
        file_id=_optional_string(observed["file_id"], "observed.file_id"),
    )
    if exists and None in (snapshot.content_hash, snapshot.size_bytes, snapshot.file_id):
        raise LocalFilePreconditionError("existing inspection snapshot is incomplete")
    if not exists and any(item is not None for item in (snapshot.content_hash, snapshot.size_bytes, snapshot.file_id)):
        raise LocalFilePreconditionError("absent inspection snapshot carries file identity")
    return target, snapshot, _exact_bool(evidence["predecessor_declared"], "predecessor_declared")


def _staging_path(target: Path, effect_id: str) -> Path:
    return target.with_name(f".{target.name}.elspeth-{effect_id}.stage")


def _lock_path(target: Path) -> Path:
    return target.with_name(f".{target.name}.elspeth.lock")


# Crashed-prepare temp bodies: mkstemp prefixes "." onto the already-hidden
# staging name, so the double leading dot plus the ".stage." infix keeps the
# glob disjoint from staging files, locks, and any user-owned name.
_BUILDING_GLOB: Final = "..*.elspeth-*.stage.*.building"
_BUILDING_STALE_SECONDS: Final = 60 * 60
_BUILDING_CLEANUP_LIMIT: Final = 16


def cleanup_stale_local_effect_building_files(
    parent: Path,
    *,
    now: float | None = None,
    older_than_seconds: float = _BUILDING_STALE_SECONDS,
    max_entries: int = _BUILDING_CLEANUP_LIMIT,
) -> int:
    """Bound cleanup of crashed-prepare temp bodies; never scans outside parent.

    A building file only survives a hard crash between mkstemp and its atomic
    replace onto the staging name; prepare unlinks it on every in-process
    failure, so anything old enough here is permanently orphaned.
    """
    if older_than_seconds < 0 or type(max_entries) is not int or max_entries < 0:
        raise ValueError("stale building cleanup bounds must be non-negative")
    current_time = time.time() if now is None else now
    removed = 0
    for path in sorted(parent.glob(_BUILDING_GLOB), key=lambda candidate: candidate.name):
        if removed >= max_entries:
            break
        try:
            result = path.lstat()
        except FileNotFoundError:
            # A concurrent sweep already removed this entry — its goal is met.
            # Every other OSError (permission, I/O) on a code-owned building
            # name is an anomaly and propagates instead of reading as a clean
            # sweep that found nothing.
            continue
        if not stat.S_ISREG(result.st_mode) or current_time - result.st_mtime < older_than_seconds:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


def _plan_hash(
    *,
    effect_id: str,
    input_kind: SinkEffectInputKind,
    descriptor_mode: SinkEffectDescriptorMode,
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
            "input_kind": input_kind.value,
            "descriptor_mode": descriptor_mode.value,
            "schema": _EVIDENCE_SCHEMA,
        }
    )


def _remove_exact_staging(path: Path, snapshot: _FileSnapshot) -> None:
    """Remove the staged body left by a failed prepare while it is still ours.

    A staged path that is already gone needs nothing, and one whose snapshot
    no longer matches is not ours to unlink. Every other failure — permission,
    I/O, a non-regular file standing where our regular staging body stood —
    is an anomaly in the code-owned staging namespace and propagates, chaining
    over the primary prepare error instead of being silently discarded.
    """
    current = _snapshot(path)
    if not current.exists or current != snapshot:
        return
    path.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def prepare_local_effect(
    *,
    effect_id: str,
    input_kind: SinkEffectInputKind,
    inspection: SinkEffectInspection,
    chunks: Iterable[bytes],
    row_count: int,
    accepted_ordinals: Sequence[int] | Callable[[], Sequence[int]],
    diverted_ordinals: Sequence[int] | Callable[[], Sequence[int]],
    encoding: str,
    format_name: str,
    stream_sequence: int,
    diversion_attribution: Sequence[DiversionAttribution] | Callable[[], Sequence[DiversionAttribution]] = (),
    max_rows: int = DEFAULT_MAX_ROWS,
) -> SinkEffectPlan:
    """Stream an exact candidate into a same-directory effect-addressed file."""
    if len(effect_id) != 64 or any(character not in "0123456789abcdef" for character in effect_id):
        raise ValueError("local-file effect_id must be a lowercase SHA-256 digest")
    if type(row_count) is not int or row_count < 0:
        raise TypeError("row_count must be a non-negative exact int")
    if type(max_rows) is not int or max_rows < 1:
        raise ValueError("max_rows must be a positive exact integer")
    if type(stream_sequence) is not int or stream_sequence < 0:
        raise ValueError("stream_sequence must be a non-negative exact int")
    if type(encoding) is not str or not encoding or type(format_name) is not str or not format_name:
        raise ValueError("encoding and format_name must be non-empty exact strings")
    if row_count > max_rows:
        raise LocalFileEffectLimitError(f"row limit exceeded: {row_count} > {max_rows}")
    target, predecessor, predecessor_declared = _inspection_snapshot(inspection, effect_id=effect_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleanup_stale_local_effect_building_files(target.parent)
    existing_storage_bytes = local_file_storage_bytes(target)
    _admit_local_file_storage(target, size_bytes=existing_storage_bytes)
    staging = _staging_path(target, effect_id)
    # An earlier plan of this effect may have been made for another target.
    for leftover in target.parent.glob(f".*.elspeth-{effect_id}.stage"):
        if leftover != staging:
            leftover.unlink(missing_ok=True)
    lock = _lock_path(target)
    descriptor_fd: int | None = None
    building: Path | None = None
    staged: _FileSnapshot | None = None
    try:
        descriptor_fd, building_name = tempfile.mkstemp(prefix=f".{staging.name}.", suffix=".building", dir=target.parent)
        building = Path(building_name)
        digest = hashlib.sha256()
        total = 0
        stream: IO[bytes] = os.fdopen(descriptor_fd, "wb")
        descriptor_fd = None
        # Bound the staging buffer independently of total file size. Even a
        # single large input chunk is admitted and written one part at a time.
        pending = bytearray()

        def admit_and_write_pending() -> None:
            # Include the full predecessor and staging body. Buffered writes
            # may not yet appear in stat(), so use the cumulative count.
            _admit_local_file_storage(target, size_bytes=existing_storage_bytes + total)
            stream.write(pending)
            pending.clear()

        with stream:
            for chunk in chunks:
                if type(chunk) is not bytes:
                    raise TypeError("local effect chunks must be exact bytes")
                if not chunk:
                    continue
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    part = view[: _COPY_CHUNK_BYTES - len(pending)]
                    pending.extend(part)
                    total += len(part)
                    view = view[len(part) :]
                    if len(pending) == _COPY_CHUNK_BYTES:
                        admit_and_write_pending()
            if pending:
                admit_and_write_pending()
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(building, staging)
        building = None
        staged = _snapshot(staging)
        if not staged.exists or staged.content_hash != digest.hexdigest() or staged.size_bytes != total or staged.file_id is None:
            raise LocalFilePreconditionError("staged file identity diverged after atomic installation")
        _fsync_directory(target.parent)
        _admit_local_file_storage(target)
    except BaseException:
        if descriptor_fd is not None:
            os.close(descriptor_fd)
        if building is not None:
            building.unlink(missing_ok=True)
        if staged is not None:
            _remove_exact_staging(staging, staged)
        _admit_local_file_storage(target)
        raise

    assert staged.content_hash is not None and staged.size_bytes is not None and staged.file_id is not None

    try:
        accepted = tuple(accepted_ordinals() if callable(accepted_ordinals) else accepted_ordinals)
        diverted = tuple(diverted_ordinals() if callable(diverted_ordinals) else diverted_ordinals)
        attribution_value = tuple(diversion_attribution() if callable(diversion_attribution) else diversion_attribution)
    except BaseException:
        _remove_exact_staging(staging, staged)
        raise
    if input_kind is SinkEffectInputKind.PIPELINE_MEMBERS:
        partition = tuple(sorted((*accepted, *diverted)))
        if partition != tuple(range(row_count)):
            _remove_exact_staging(staging, staged)
            raise LocalFilePreconditionError("pipeline accepted/diverted ordinals must exactly partition every input row")
    elif accepted or diverted:
        _remove_exact_staging(staging, staged)
        raise LocalFilePreconditionError("audit-export effects cannot carry pipeline member dispositions")
    try:
        attribution = parse_diversion_attribution(attribution_value, diverted_ordinals=diverted)
    except ValueError as exc:
        _remove_exact_staging(staging, staged)
        raise LocalFilePreconditionError(str(exc)) from exc
    descriptor_hash = staged.content_hash
    descriptor_size = staged.size_bytes
    if input_kind is SinkEffectInputKind.PIPELINE_MEMBERS and not accepted:
        descriptor_mode = SinkEffectDescriptorMode.NO_PUBLICATION
        if predecessor.exists and predecessor_declared:
            if predecessor.content_hash is None or predecessor.size_bytes is None:
                _remove_exact_staging(staging, staged)
                raise LocalFilePreconditionError("existing no-publication predecessor has incomplete descriptor evidence")
            publication_kind = "inherited"
            descriptor_hash = predecessor.content_hash
            descriptor_size = predecessor.size_bytes
        else:
            publication_kind = "virtual"
            descriptor_hash = hashlib.sha256(b"").hexdigest()
            descriptor_size = 0
    elif (
        not diverted
        and predecessor.exists
        and predecessor.content_hash == staged.content_hash
        and predecessor.size_bytes == staged.size_bytes
    ):
        publication_kind = "inherited"
        descriptor_mode = SinkEffectDescriptorMode.NO_PUBLICATION
    elif not diverted and not predecessor.exists and staged.size_bytes == 0:
        publication_kind = "virtual"
        descriptor_mode = SinkEffectDescriptorMode.NO_PUBLICATION
    else:
        publication_kind = "atomic_replace"
        descriptor_mode = SinkEffectDescriptorMode.PRECOMPUTED

    evidence_value = LocalFileEffectPlanEvidence(
        target_path=str(target),
        staging_path=str(staging),
        lock_path=str(lock),
        predecessor_exists=predecessor.exists,
        predecessor_hash=predecessor.content_hash,
        predecessor_size=predecessor.size_bytes,
        predecessor_file_id=predecessor.file_id,
        predecessor_declared=predecessor_declared,
        staged_hash=descriptor_hash,
        staged_size=descriptor_size,
        staged_file_id=staged.file_id,
        encoding=encoding,
        format_name=format_name,
        stream_sequence=stream_sequence,
        publication_kind=publication_kind,
        accepted_ordinals=accepted,
        diverted_ordinals=diverted,
        diversion_attribution=attribution,
    )
    evidence = evidence_value.as_mapping()
    descriptor = ArtifactDescriptor.for_file(path=str(target), content_hash=descriptor_hash, size_bytes=descriptor_size)
    if descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION:
        staging.unlink()
        _fsync_directory(staging.parent)
        _admit_local_file_storage(target)
    try:
        return SinkEffectPlan(
            effect_id=effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=input_kind,
            descriptor_mode=descriptor_mode,
            inspection_mode=inspection.mode,
            target=descriptor.path_or_uri,
            plan_hash=_plan_hash(
                effect_id=effect_id,
                input_kind=input_kind,
                descriptor_mode=descriptor_mode,
                descriptor=descriptor,
                evidence=evidence,
            ),
            payload_hash=descriptor_hash,
            expected_descriptor=descriptor,
            safe_evidence=evidence,
        )
    except BaseException:
        _remove_exact_staging(staging, staged)
        raise


def _parse_plan(plan: SinkEffectPlan) -> tuple[LocalFileEffectPlanEvidence, Path, Path, Path, ArtifactDescriptor]:
    if (
        plan.descriptor_mode
        not in {
            SinkEffectDescriptorMode.PRECOMPUTED,
            SinkEffectDescriptorMode.NO_PUBLICATION,
        }
        or plan.expected_descriptor is None
    ):
        raise LocalFilePreconditionError("local-file effect requires a precomputed exact descriptor")
    evidence = LocalFileEffectPlanEvidence.from_mapping(plan.safe_evidence)
    target = _normalize_path(Path(evidence.target_path))
    staging = _normalize_path(Path(evidence.staging_path))
    lock = _normalize_path(Path(evidence.lock_path))
    if staging != _staging_path(target, plan.effect_id) or lock != _lock_path(target):
        raise LocalFilePreconditionError("local-file plan paths are not effect-addressed in the target directory")
    expected = ArtifactDescriptor.for_file(path=str(target), content_hash=evidence.staged_hash, size_bytes=evidence.staged_size)
    if plan.target != expected.path_or_uri or plan.expected_descriptor != expected or plan.payload_hash != evidence.staged_hash:
        raise LocalFilePreconditionError("local-file plan descriptor diverges from staged evidence")
    expected_hash = _plan_hash(
        effect_id=plan.effect_id,
        input_kind=plan.input_kind,
        descriptor_mode=plan.descriptor_mode,
        descriptor=expected,
        evidence=evidence.as_mapping(),
    )
    if plan.plan_hash != expected_hash:
        raise LocalFilePreconditionError("local-file plan hash does not bind its exact evidence")
    return evidence, target, staging, lock, expected


def present_before_first_publication(plan: SinkEffectPlan, target: Path) -> bool:
    """Verify the first publishing plan without inspecting the live file again."""
    try:
        evidence, original, _, _, _ = _parse_plan(plan)
    except (LocalFilePreconditionError, KeyError, ValueError, TypeError) as exc:
        raise AuditIntegrityError("Invalid first local file publication plan") from exc
    if (
        original != target
        or evidence.predecessor_declared
        or evidence.publication_kind != "atomic_replace"
        or plan.descriptor_mode is not SinkEffectDescriptorMode.PRECOMPUTED
        or not evidence.accepted_ordinals
    ):
        raise AuditIntegrityError("First local file publication does not establish this target")
    return evidence.predecessor_exists


def _matches(snapshot: _FileSnapshot, *, exists: bool, content_hash: str | None, size: int | None, file_id: str | None) -> bool:
    return (
        snapshot.exists is exists and snapshot.content_hash == content_hash and snapshot.size_bytes == size and snapshot.file_id == file_id
    )


@contextmanager
def _bounded_lock(path: Path) -> Iterator[None]:
    """The coordinator bounds the wait after a stop through check_publication_wait."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        waited = False
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = True
                check_publication_wait(acquired=False)
                time.sleep(0.01)
        try:
            if waited:
                check_publication_wait(acquired=True)
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _after_replace(_target: Path) -> None:
    """Crash-test seam after the observable rename and before return."""


def _no_access_acl(fd: int) -> bool:
    try:
        os.getxattr(fd, "system.posix_acl_access")
    except OSError as exc:
        return exc.errno in (errno.ENODATA, errno.EOPNOTSUPP)  # no list on this file, or none on this file system
    return False


def _copy_replacement_access(fd: int, target: Path, evidence: LocalFileEffectPlanEvidence) -> None:
    staged = os.fstat(fd)
    if _stable_file_id(staged) != evidence.staged_file_id:
        raise LocalFilePreconditionError("staged file changed before publication")
    try:
        with target.open("rb") as source:
            prior = os.fstat(source.fileno())
            if not stat.S_ISREG(prior.st_mode) or _stable_file_id(prior) != evidence.predecessor_file_id:
                raise LocalFilePreconditionError("target changed before publication")
            if not (prior.st_uid == staged.st_uid == os.geteuid() and _no_access_acl(fd) and _no_access_acl(source.fileno())):
                return
        if staged.st_gid != prior.st_gid:
            os.fchown(fd, -1, prior.st_gid)
        os.fchmod(fd, prior.st_mode & 0o777)
    except OSError:
        return  # Access copying is optional. The staged file stays private.


def commit_local_effect(plan: SinkEffectPlan) -> SinkEffectCommitResult:
    """CAS the target from its inspected pre-image to the exact staged inode."""
    evidence, target, staging, lock, expected = _parse_plan(plan)
    if plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION:
        raise LocalFilePreconditionError("no-publication local effects must be finalized without commit")
    with _bounded_lock(lock):
        replacing = plan.input_kind is SinkEffectInputKind.PIPELINE_MEMBERS and evidence.predecessor_exists
        if replacing:
            stage = stat_if_present(staging)
            if stage is not None and stat.S_ISREG(stage.st_mode) and stat.S_IMODE(stage.st_mode) & ~0o600:
                with staging.open("rb") as handle:
                    if _stable_file_id(os.fstat(handle.fileno())) != evidence.staged_file_id:
                        raise LocalFilePreconditionError("staged file changed before access reset")
                    os.fchmod(handle.fileno(), 0o600)
        current = _snapshot(target)
        if not _matches(
            current,
            exists=evidence.predecessor_exists,
            content_hash=evidence.predecessor_hash,
            size=evidence.predecessor_size,
            file_id=evidence.predecessor_file_id,
        ):
            raise LocalFilePreconditionError("target pre-image no longer matches the durable local-file plan")
        candidate = _snapshot(staging)
        if not _matches(
            candidate,
            exists=True,
            content_hash=evidence.staged_hash,
            size=evidence.staged_size,
            file_id=evidence.staged_file_id,
        ):
            raise LocalFilePreconditionError("staging hash, size, path, or file identity no longer matches the durable plan")
        with staging.open("rb") as stream:
            os.fsync(stream.fileno())
            if replacing and sys.platform == "linux":
                _copy_replacement_access(stream.fileno(), target, evidence)
        os.replace(staging, target)
        _after_replace(target)
        _fsync_directory(target.parent)
        published = _snapshot(target)
        if not _matches(
            published,
            exists=True,
            content_hash=evidence.staged_hash,
            size=evidence.staged_size,
            file_id=evidence.staged_file_id,
        ):
            raise LocalFilePreconditionError("published target does not retain the planned staged file identity")
        _admit_local_file_storage(target)
    return SinkEffectCommitResult(
        descriptor=expected,
        evidence={"file_id": evidence.staged_file_id, "publication": "atomic_replace"},
        accepted_ordinals=evidence.accepted_ordinals,
        diverted_ordinals=evidence.diverted_ordinals,
    )


def reconcile_local_effect(plan: SinkEffectPlan, *, plugin_name: str, replaces_target: bool = False) -> SinkEffectReconcileResult:
    """Classify target state using the closed NOT_APPLIED/APPLIED/UNKNOWN set.

    With ``replaces_target`` a first write that finds its exact bytes at the
    target is applied, also when they were copied to another file since.

    A folder that is missing or cannot be read says nothing about the write, so
    it raises ``SinkEffectTargetUnavailableError``.
    """
    try:
        evidence, target, staging, _lock, expected = _parse_plan(plan)
        target.parent.stat()
        current = _snapshot(target)
        candidate = _snapshot(staging)
    except (LocalFileEffectError, NotADirectoryError) as exc:
        return SinkEffectReconcileResult.unknown(evidence={"reason": type(exc).__name__})
    except OSError as exc:
        raise SinkEffectTargetUnavailableError(plugin_name, exc) from exc

    any_file_with_its_bytes = (
        replaces_target and plan.input_kind is SinkEffectInputKind.PIPELINE_MEMBERS and not evidence.predecessor_declared
    )
    applied = _matches(
        current,
        exists=True,
        content_hash=evidence.staged_hash,
        size=evidence.staged_size,
        file_id=current.file_id if any_file_with_its_bytes else evidence.staged_file_id,
    )
    if applied and not candidate.exists:
        return SinkEffectReconcileResult.applied(
            expected,
            evidence={"file_id": current.file_id, "publication": "atomic_replace"},
        )

    candidate_exact = _matches(
        candidate,
        exists=True,
        content_hash=evidence.staged_hash,
        size=evidence.staged_size,
        file_id=evidence.staged_file_id,
    )
    predecessor_exact = _matches(
        current,
        exists=evidence.predecessor_exists,
        content_hash=evidence.predecessor_hash,
        size=evidence.predecessor_size,
        file_id=evidence.predecessor_file_id,
    )
    if candidate_exact and predecessor_exact:
        return SinkEffectReconcileResult.not_applied(evidence={"staging": "exact", "target": "predecessor"})
    return SinkEffectReconcileResult.unknown(
        evidence={
            "staging": "exact" if candidate_exact else "divergent",
            "target": "predecessor" if predecessor_exact else "ambiguous",
            "target_found": _snapshot_mapping(current),
            "target_planned_for": _snapshot_mapping(
                _FileSnapshot(
                    evidence.predecessor_exists, evidence.predecessor_hash, evidence.predecessor_size, evidence.predecessor_file_id
                )
            ),
        }
    )


def local_effect_needs_new_plan(plan: SinkEffectPlan, *, commit_started: bool) -> bool:
    """Say whether a write that replaces its target must look at the changed target again.

    The staged file leaves its place only when it is swapped in. So a plan
    whose commit was begun was not published while its staged file is there;
    without the staged file the target may be this run's own, changed since.
    """
    try:
        evidence, target, staging, _lock, _expected = _parse_plan(plan)
        current = _snapshot(target)
        candidate = _snapshot(staging)
    except (LocalFileEffectError, OSError):
        return False
    if evidence.predecessor_declared:
        return False
    if plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION:
        # "inherited" claims that the target already holds the bytes to be written.
        return evidence.publication_kind == "inherited" and (current.content_hash, current.size_bytes) != (
            evidence.staged_hash,
            evidence.staged_size,
        )
    return not commit_started or _matches(
        candidate,
        exists=True,
        content_hash=evidence.staged_hash,
        size=evidence.staged_size,
        file_id=evidence.staged_file_id,
    )


def continuation_emission(
    *,
    append_mode: bool,
    predecessor_declared: bool,
    current_member_effect_ids: Collection[str | None],
    target_snapshot_members: Sequence[SinkEffectMember],
) -> tuple[bool, tuple[SinkEffectMember, ...]]:
    """Select baseline inclusion and the members one rebuild must serialize.

    Append-mode rebuilds treat the target file as the durable prefix: at the
    first effect it holds pre-run content, at successors it holds the
    predecessor's exact output (pinned by inspection and the commit CAS), so
    only current members are re-serialized behind it. Re-serializing
    predecessor snapshot members instead would drop the pre-run bytes, which
    member rows cannot represent. Replace-mode rebuilds serialize the full
    cumulative snapshot and never include file bytes.
    """
    if not append_mode:
        return False, tuple(target_snapshot_members)
    if not predecessor_declared:
        return True, tuple(target_snapshot_members)
    return True, tuple(member for member in target_snapshot_members if member.member_effect_id in current_member_effect_ids)


def iter_path_chunks(path: Path) -> Iterator[bytes]:
    """Yield bounded chunks from a baseline file without retaining it in memory."""
    with path.open("rb") as stream:
        yield from iter(lambda: stream.read(_COPY_CHUNK_BYTES), b"")


__all__ = [
    "DEFAULT_MAX_ROWS",
    "LocalFileEffectError",
    "LocalFileEffectLimitError",
    "LocalFileEffectPlanEvidence",
    "LocalFilePreconditionError",
    "LocalFileUnsupportedIdentity",
    "cleanup_stale_local_effect_building_files",
    "commit_local_effect",
    "continuation_emission",
    "inspect_local_effect",
    "iter_path_chunks",
    "local_file_storage_admission",
    "local_file_storage_bytes",
    "predecessor_local_path",
    "prepare_local_effect",
    "present_before_first_publication",
    "reconcile_local_effect",
]
