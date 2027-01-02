"""Recoverable create-only directory bundle publication tests."""

from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.contracts.audit_export import AuditExportDerivationConfig, derive_audit_export_bundle
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.sink_effects import (
    AuditExportFormat,
    AuditExportSignedManifestInput,
    AuditExportSigningMode,
    AuditExportSnapshotChunkInput,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectInspectionRequest,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
    _create_restricted_audit_export_snapshot_reader,
)
from elspeth.core import audit_export_verifier as verifier_module
from elspeth.core.audit_export_verifier import MappingAuditExportVerificationKeyResolver, verify_audit_export
from elspeth.plugins.sinks import _audit_export_bundle_effects as bundle_effects

EFFECT_ID = "e" * 64
COMPLETED_AT = "2026-07-16T12:00:00.000001Z"


def _snapshot(
    records: tuple[dict[str, object], ...] = (
        {
            "completed_at": COMPLETED_AT,
            "formula": "=1+1",
            "record_type": "run",
            "run_id": "run-1",
            "status": "completed",
        },
        {"node_id": "source", "record_type": "node", "run_id": "run-1"},
    ),
    *,
    signed: bool = False,
) -> tuple[SinkEffectAuditExportSnapshotInput, bytes]:
    config = AuditExportDerivationConfig(
        source_run_id="run-1",
        source_status="completed",
        source_completed_at=COMPLETED_AT,
        export_format="csv",
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="test-compartment",
        serialization_version="audit-export-v5",
        chunking_algorithm_version="complete-frame-v1",
        include_raw_error_rows=False,
        per_chunk_byte_limit=1024 * 1024,
        per_chunk_record_limit=1,
        signing_mode="hmac_sha256" if signed else "unsigned",
        signer_key_id="audit-key-v1" if signed else "UNSIGNED",
        signing_key=b"audit-test-key" if signed else None,
    )
    current_records: tuple[dict[str, object], ...] = (
        {"record_type": "audit_export_config", "public_config": config.public_snapshot_config()},
        {
            "record_type": "auth_event_coverage",
            "policy": "omitted",
            "selection_cutoff": None,
            "selection_basis": None,
            "selected_count": None,
            "reason": "not_requested",
        },
        *records,
    )
    bundle = derive_audit_export_bundle(current_records, config)
    chunks = tuple(
        AuditExportSnapshotChunkInput(
            ordinal=chunk.ordinal,
            content_ref=chunk.descriptor.content_ref,
            content_hash=chunk.descriptor.content_hash,
            size_bytes=chunk.descriptor.size_bytes,
            record_count=chunk.record_count,
        )
        for chunk in bundle.chunks
    )
    objects = {chunk.descriptor.content_ref: chunk.content for chunk in bundle.chunks}
    objects[bundle.signed_manifest.content_ref] = bundle.signed_manifest_bytes
    reader = _create_restricted_audit_export_snapshot_reader(
        snapshot_id=bundle.snapshot_id,
        source_run_id=config.source_run_id,
        registry_key_hash=bundle.registry_key_hash,
        manifest_hash=bundle.manifest_hash,
        snapshot_hash=bundle.snapshot_hash,
        export_format=AuditExportFormat.CSV,
        signing_mode=AuditExportSigningMode.HMAC_SHA256 if signed else AuditExportSigningMode.UNSIGNED,
        signer_key_id="audit-key-v1" if signed else "UNSIGNED",
        record_count=len(bundle.record_frames),
        total_bytes=sum(len(frame) for frame in bundle.record_frames),
        serialization_version="audit-export-v5",
        exported_at=COMPLETED_AT,
        source_completed_at=COMPLETED_AT,
        source_status="completed",
        last_chunk_seal_hash=bundle.last_chunk_seal_hash,
        snapshot_seal_hash=bundle.snapshot_seal_hash,
        chunks=chunks,
        signed_manifest=bundle.signed_manifest,
        store_resolver=objects.__getitem__,
        record_counter=lambda content: content.count(b"\n"),
        signed_manifest_verifier=lambda _content, _descriptor: None,
    )
    return (
        SinkEffectAuditExportSnapshotInput(
            snapshot_id=bundle.snapshot_id,
            source_run_id=config.source_run_id,
            registry_key_hash=bundle.registry_key_hash,
            manifest_hash=bundle.manifest_hash,
            snapshot_hash=bundle.snapshot_hash,
            serialization_version="audit-export-v5",
            export_format=AuditExportFormat.CSV,
            signing_mode=AuditExportSigningMode.HMAC_SHA256 if signed else AuditExportSigningMode.UNSIGNED,
            signer_key_id="audit-key-v1" if signed else "UNSIGNED",
            record_count=len(bundle.record_frames),
            total_bytes=sum(len(frame) for frame in bundle.record_frames),
            chunk_count=len(chunks),
            chunks=chunks,
            signed_manifest=bundle.signed_manifest,
            reader=reader,
        ),
        bundle.signed_manifest_bytes,
    )


def _forged_snapshot(record: dict[str, object]) -> tuple[SinkEffectAuditExportSnapshotInput, dict[str, bytes]]:
    return _forged_snapshot_frame(canonical_json(record).encode("utf-8"))


def _forged_snapshot_frame(frame: bytes) -> tuple[SinkEffectAuditExportSnapshotInput, dict[str, bytes]]:
    chunk_bytes = frame + b"\n"
    chunk_hash = hashlib.sha256(chunk_bytes).hexdigest()
    chunk = AuditExportSnapshotChunkInput(0, f"sha256:{chunk_hash}", chunk_hash, len(chunk_bytes), 1)
    manifest_object = {
        "chunk_count": 1,
        "derivation_version": "audit-export-derivation-v1",
        "export_format": "csv",
        "exported_at": COMPLETED_AT,
        "final_hash": "6" * 64,
        "hash_algorithm": "sha256",
        "last_chunk_seal_hash": "7" * 64,
        "manifest_hash": "3" * 64,
        "record_chain_algorithm": "sha256_concat_record_sha256_v1",
        "record_count": 1,
        "record_type": "manifest",
        "registry_key_hash": "2" * 64,
        "run_id": "run-1",
        "schema": "elspeth.audit-export-manifest.v2",
        "signature": None,
        "signature_algorithm": "unsigned",
        "signature_key_id": "UNSIGNED",
        "snapshot_hash": "4" * 64,
        "snapshot_id": "1" * 64,
        "snapshot_seal_hash": "8" * 64,
        "source_completed_at": COMPLETED_AT,
        "source_status": "completed",
        "total_bytes": len(chunk_bytes),
    }
    manifest_bytes = canonical_json(manifest_object).encode("utf-8")
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    descriptor = AuditExportSignedManifestInput(
        content_ref=f"sha256:{manifest_hash}",
        content_hash=manifest_hash,
        size_bytes=len(manifest_bytes),
        manifest_schema="elspeth.audit-export-manifest.v2",
        derivation_version="audit-export-derivation-v1",
        signature_algorithm=AuditExportSigningMode.UNSIGNED,
        signature_key_id="UNSIGNED",
        record_chain_algorithm="sha256_concat_record_sha256_v1",
        final_hash="6" * 64,
        signature=None,
    )
    objects = {chunk.content_ref: chunk_bytes, descriptor.content_ref: manifest_bytes}
    reader = _create_restricted_audit_export_snapshot_reader(
        snapshot_id="1" * 64,
        source_run_id="run-1",
        registry_key_hash="2" * 64,
        manifest_hash="3" * 64,
        snapshot_hash="4" * 64,
        export_format=AuditExportFormat.CSV,
        signing_mode=AuditExportSigningMode.UNSIGNED,
        signer_key_id="UNSIGNED",
        record_count=1,
        total_bytes=len(chunk_bytes),
        serialization_version="audit-export-v5",
        exported_at=COMPLETED_AT,
        source_completed_at=COMPLETED_AT,
        source_status="completed",
        last_chunk_seal_hash="7" * 64,
        snapshot_seal_hash="8" * 64,
        chunks=(chunk,),
        signed_manifest=descriptor,
        store_resolver=objects.__getitem__,
        record_counter=lambda content: content.count(b"\n"),
        signed_manifest_verifier=lambda _content, _descriptor: None,
    )
    return (
        SinkEffectAuditExportSnapshotInput(
            snapshot_id="1" * 64,
            source_run_id="run-1",
            registry_key_hash="2" * 64,
            manifest_hash="3" * 64,
            snapshot_hash="4" * 64,
            serialization_version="audit-export-v5",
            export_format=AuditExportFormat.CSV,
            signing_mode=AuditExportSigningMode.UNSIGNED,
            signer_key_id="UNSIGNED",
            record_count=1,
            total_bytes=len(chunk_bytes),
            chunk_count=1,
            chunks=(chunk,),
            signed_manifest=descriptor,
            reader=reader,
        ),
        objects,
    )


def _prepare(target: Path, snapshot: SinkEffectAuditExportSnapshotInput | None = None):
    effect_input = snapshot or _snapshot()[0]
    inspection = bundle_effects.inspect_audit_export_bundle(
        target_path=target,
        request=SinkEffectInspectionRequest(effect_id=EFFECT_ID, target="{}", predecessor_descriptor=None),
    )
    return bundle_effects.prepare_audit_export_bundle(
        target_path=target,
        request=SinkEffectPrepareRequest(
            effect_id=EFFECT_ID,
            effect_input=effect_input,
            inspection=inspection,
        ),
    )


def _stage(plan) -> Path:
    return Path(str(plan.safe_evidence["staging_path"]))


def _target(plan) -> Path:
    return Path(str(plan.safe_evidence["target_path"]))


def test_csv_projects_run_and_call_origins(tmp_path: Path) -> None:
    snapshot, _ = _snapshot(
        records=(
            {"record_type": "run", "run_id": "run-1", "run_mode": "replay", "replay_from_run_id": "source"},
            {"record_type": "call", "run_id": "run-1", "call_id": "new", "source_call_id": "original"},
            {"record_type": "call", "run_id": "run-1", "call_id": "other", "source_call_id": None},
        )
    )
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    with (stage / "run.csv").open(newline="", encoding="utf-8") as stream:
        (run,) = csv.DictReader(stream)
        assert (run["run_mode"], run["replay_from_run_id"]) == ("replay", "source")
    with (stage / "call.csv").open(newline="", encoding="utf-8") as stream:
        assert [row["source_call_id"] for row in csv.DictReader(stream)] == ["original", ""]


def test_verification_records_have_a_dedicated_csv_with_exact_difference_evidence(tmp_path: Path) -> None:
    records = tuple(
        {
            "record_type": "call_verification",
            "run_id": "run-1",
            "current_call_id": f"current-{index}",
            "source_run_id": "source-run",
            "source_call_id": f"source-{index}" if is_match is not None else None,
            "is_match": is_match,
            "differences_json": differences,
            "recorded_at": COMPLETED_AT,
        }
        for index, (is_match, differences) in enumerate(
            ((True, "{}"), (False, '{"response_hash":{"expected":"a","actual":"b"}}'), (None, '{"reason":"missing_source_call"}'))
        )
    )
    snapshot, _manifest_bytes = _snapshot(records=records)
    plan = _prepare(tmp_path / "audit", snapshot)
    with (_stage(plan) / "call_verification.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["current_call_id"] for row in rows] == [record["current_call_id"] for record in records]
    assert [row["differences_json"] for row in rows] == [record["differences_json"] for record in records]
    assert [row["is_match"] for row in rows] == ["True", "False", ""]
    assert [row["source_call_id"] for row in rows] == ["source-0", "source-1", ""]


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        pytest.param(float(2**60), "1.152921504606847e+18", id="2**60"),
        pytest.param(float(2**53), "9007199254740992.0", id="2**53"),
        pytest.param(-float(2**60), "-1.152921504606847e+18", id="minus-2**60"),
        pytest.param([float(2**60)], "[1.152921504606847e+18]", id="list-of-2**60"),
    ],
)
def test_csv_bundle_with_a_double_beyond_2_53_verifies(tmp_path: Path, value: object, cell: str) -> None:
    record = {"record_type": "node", "run_id": "run-1", "node_id": "n", "config": {"value": value}}
    snapshot, _manifest_bytes = _snapshot(records=(record,), signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})

    report = verify_audit_export(stage, key_resolver=resolver)

    assert report.authenticated is True
    with (stage / "node.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["config.value"] == cell


def test_csv_bundle_refuses_a_non_canonical_over_range_integer_frame_as_input_error(tmp_path: Path) -> None:
    canonical_frame = canonical_json({"record_type": "node", "run_id": "run-1", "node_id": "n", "config": {"value": float(2**60)}}).encode(
        "utf-8"
    )
    frame = canonical_frame.replace(b"1152921504606847000", b"1152921504606846977")
    assert frame != canonical_frame
    snapshot, _objects = _forged_snapshot_frame(frame)

    # The decoder refuses an over-range integer literal that is not a double's
    # canonical form, so the frame is refused as invalid JSON.
    with pytest.raises(bundle_effects.AuditExportBundleInputError, match="verified data chunk contains invalid JSON"):
        _prepare(tmp_path / "audit", snapshot)


def test_csv_bundle_keeps_a_safe_integer_as_an_integer(tmp_path: Path) -> None:
    record = {"record_type": "node", "run_id": "run-1", "node_id": "n", "config": {"value": 2**53 - 1}}
    snapshot, _manifest_bytes = _snapshot(records=(record,))

    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    with (stage / "node.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))

    assert rows[0]["config.value"] == "9007199254740991"


@pytest.mark.parametrize("signed", [False, True])
def test_prepare_pins_exact_csv_files_manifest_and_aggregate_hash(tmp_path: Path, signed: bool) -> None:
    snapshot, manifest_bytes = _snapshot(signed=signed)
    plan = _prepare(tmp_path / "audit", snapshot)
    stage = _stage(plan)

    assert sorted(path.name for path in stage.iterdir()) == [
        "audit_export_config.csv",
        "audit_manifest.v2.json",
        "audit_records.v5.jsonl",
        "auth_event_coverage.csv",
        "node.csv",
        "run.csv",
    ]
    assert (stage / "audit_manifest.v2.json").read_bytes() == manifest_bytes
    assert (stage / "audit_records.v5.jsonl").read_bytes() == (
        b"".join(snapshot.reader.iter_verified_chunks()) + snapshot.reader.read_verified_signed_manifest()
    )
    assert not manifest_bytes.endswith(b"\n")
    with (stage / "run.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["formula"] == "'=1+1"

    files = list(plan.safe_evidence["files"])
    assert [entry["relative_path"] for entry in files] == [
        "audit_export_config.csv",
        "audit_manifest.v2.json",
        "audit_records.v5.jsonl",
        "auth_event_coverage.csv",
        "node.csv",
        "run.csv",
    ]
    manifest_entry = files[1]
    assert manifest_entry == {
        "content_hash": snapshot.signed_manifest.content_hash,
        "relative_path": "audit_manifest.v2.json",
        "size_bytes": snapshot.signed_manifest.size_bytes,
    }
    manifest = {"files": files, "schema": "elspeth.audit-export-directory-bundle.v1"}
    expected_bundle_hash = hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()
    assert plan.payload_hash == expected_bundle_hash
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == expected_bundle_hash
    assert plan.expected_descriptor.size_bytes == sum(int(entry["size_bytes"]) for entry in files)


def test_signed_portable_csv_bundle_verifies_every_delivered_projection(tmp_path: Path) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    plan = _prepare(tmp_path / "audit", snapshot)
    stage = _stage(plan)
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})

    report = verify_audit_export(stage, key_resolver=resolver)

    assert report.format == "csv"
    assert report.authenticated is True
    assert report.signer_key_id == "audit-key-v1"
    assert report.artifact_digest == plan.payload_hash

    run_csv = stage / "run.csv"
    original = run_csv.read_bytes()
    run_csv.write_bytes(original + b"changed")
    with pytest.raises(AuditIntegrityError, match="projection"):
        verify_audit_export(stage, key_resolver=resolver)


def test_portable_csv_verification_captures_every_delivered_file_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    original_open = os.open
    opened: dict[str, int] = {}

    def tracked_open(
        path: str | bytes | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        candidate = Path(os.fsdecode(path))
        if candidate.parent == stage:
            opened[candidate.name] = opened.get(candidate.name, 0) + 1
            assert flags & os.O_NOFOLLOW
            assert flags & os.O_NONBLOCK
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", tracked_open)

    assert verify_audit_export(stage, key_resolver=resolver).authenticated is True
    assert opened == {path.name: 1 for path in stage.iterdir()}


def test_portable_csv_verification_reports_the_private_snapshot_after_source_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    plan = _prepare(tmp_path / "audit", snapshot)
    stage = _stage(plan)
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    original_inspect_export = verifier_module._inspect_export
    changed = False

    def change_source_after_capture(source):
        nonlocal changed
        inspected = original_inspect_export(source)
        if not changed:
            run_csv = stage / "run.csv"
            run_csv.write_bytes(run_csv.read_bytes() + b"source-path-changed-after-private-capture")
            changed = True
        return inspected

    monkeypatch.setattr(verifier_module, "_inspect_export", change_source_after_capture)

    report = verify_audit_export(stage, key_resolver=resolver)

    assert changed
    assert report.artifact_digest == plan.payload_hash
    assert (stage / "run.csv").read_bytes().endswith(b"source-path-changed-after-private-capture")


@pytest.mark.parametrize("mutation", ["append", "same_bytes_replacement", "symlink_replacement"])
def test_portable_csv_bundle_refuses_projection_changes_during_private_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    target = stage / "run.csv"
    target_inode = target.stat().st_ino
    original_read = os.read
    changed = False

    def change_during_capture(descriptor: int, size: int) -> bytes:
        nonlocal changed
        block = original_read(descriptor, size)
        if block and os.fstat(descriptor).st_ino == target_inode and not changed:
            if mutation == "append":
                target.write_bytes(target.read_bytes() + b"tampered-during-capture")
            elif mutation == "same_bytes_replacement":
                replacement = tmp_path / "same-bytes-replacement"
                replacement.write_bytes(target.read_bytes())
                replacement.replace(target)
            else:
                target.unlink()
                target.symlink_to(stage / "node.csv")
            changed = True
        return block

    monkeypatch.setattr(os, "read", change_during_capture)

    with pytest.raises(AuditIntegrityError):
        verify_audit_export(stage, key_resolver=resolver)

    assert changed


def test_portable_csv_bundle_refuses_a_cryptographically_mixed_capture(tmp_path: Path) -> None:
    first, _manifest_bytes = _snapshot(signed=True)
    second, _manifest_bytes = _snapshot(
        records=(
            {
                "completed_at": COMPLETED_AT,
                "formula": "different",
                "record_type": "run",
                "run_id": "run-1",
                "status": "completed",
            },
            {"node_id": "source", "record_type": "node", "run_id": "run-1"},
        ),
        signed=True,
    )
    first_stage = _stage(_prepare(tmp_path / "first", first))
    second_stage = _stage(_prepare(tmp_path / "second", second))
    (first_stage / "run.csv").write_bytes((second_stage / "run.csv").read_bytes())
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})

    with pytest.raises(AuditIntegrityError, match="projection"):
        verify_audit_export(first_stage, key_resolver=resolver)


@pytest.mark.parametrize("replacement", ["copy", "symlink"])
def test_portable_csv_bundle_refuses_directory_identity_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    original_directory_names = verifier_module._directory_names
    changed = False

    def replace_after_enumeration(path: Path) -> tuple[str, ...]:
        nonlocal changed
        names = original_directory_names(path)
        if not changed:
            moved = path.with_name(f"{path.name}-moved")
            path.rename(moved)
            if replacement == "copy":
                shutil.copytree(moved, path)
            else:
                path.symlink_to(moved, target_is_directory=True)
            changed = True
        return names

    monkeypatch.setattr(verifier_module, "_directory_names", replace_after_enumeration)

    with pytest.raises(AuditIntegrityError):
        verify_audit_export(stage, key_resolver=resolver)

    assert changed


def test_portable_csv_bundle_refuses_truthful_oversize_before_content_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    monkeypatch.setattr(verifier_module, "AUDIT_EXPORT_MAX_DELIVERED_BYTES", 1)

    def unexpected_read(_descriptor: int, _size: int) -> bytes:
        raise AssertionError("oversized metadata must be rejected before content read")

    monkeypatch.setattr(os, "read", unexpected_read)

    with pytest.raises(AuditIntegrityError, match="byte maximum"):
        verify_audit_export(stage, key_resolver=resolver)


def test_portable_csv_bundle_caps_a_growing_file_at_its_declared_size_plus_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    target = stage / "run.csv"
    initial_size = target.stat().st_size
    target_inode = target.stat().st_ino
    original_read = os.read
    changed = False
    target_bytes_read = 0

    def grow_before_read(descriptor: int, size: int) -> bytes:
        nonlocal changed, target_bytes_read
        is_target = os.fstat(descriptor).st_ino == target_inode
        if is_target and not changed:
            with target.open("ab") as stream:
                stream.write(b"x" * 4096)
            changed = True
        block = original_read(descriptor, size)
        if is_target:
            target_bytes_read += len(block)
        return block

    monkeypatch.setattr(os, "read", grow_before_read)

    with pytest.raises(AuditIntegrityError, match="byte maximum"):
        verify_audit_export(stage, key_resolver=resolver)

    assert changed
    assert target_bytes_read == initial_size + 1


@pytest.mark.parametrize(
    "mutation",
    [
        "extra",
        "missing",
        "rename",
        "symlink",
        "fifo",
        "nested",
        "case_alias",
        "manifest",
        "portable_record",
        "row_order",
    ],
)
def test_portable_csv_bundle_refuses_file_set_and_type_mutations(tmp_path: Path, mutation: str) -> None:
    records: tuple[dict[str, object], ...] | None = None
    if mutation == "row_order":
        records = (
            {
                "completed_at": COMPLETED_AT,
                "record_type": "run",
                "run_id": "run-1",
                "status": "completed",
            },
            {
                "completed_at": COMPLETED_AT,
                "record_type": "run",
                "run_id": "run-2",
                "status": "completed",
            },
            {"node_id": "source", "record_type": "node", "run_id": "run-1"},
        )
    snapshot, _manifest_bytes = _snapshot(signed=True, **({"records": records} if records is not None else {}))
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    if mutation == "extra":
        (stage / "extra.csv").write_bytes(b"record_type\r\n")
    elif mutation == "missing":
        (stage / "node.csv").unlink()
    elif mutation == "rename":
        (stage / "node.csv").rename(stage / "nodes.csv")
    elif mutation == "symlink":
        (stage / "node.csv").unlink()
        (stage / "node.csv").symlink_to(stage / "run.csv")
    elif mutation == "fifo":
        (stage / "node.csv").unlink()
        os.mkfifo(stage / "node.csv")
    elif mutation == "nested":
        (stage / "node.csv").unlink()
        (stage / "node.csv").mkdir()
    elif mutation == "case_alias":
        (stage / "RUN.csv").write_bytes(b"record_type\r\n")
    elif mutation == "manifest":
        manifest = stage / "audit_manifest.v2.json"
        manifest.write_bytes(manifest.read_bytes() + b"changed")
    elif mutation == "portable_record":
        records_path = stage / "audit_records.v5.jsonl"
        records_path.write_bytes(records_path.read_bytes().replace(b'"run-1"', b'"run-x"', 1))
    else:
        run_csv = stage / "run.csv"
        lines = run_csv.read_bytes().splitlines(keepends=True)
        assert len(lines) == 3
        run_csv.write_bytes(lines[0] + lines[2] + lines[1])

    with pytest.raises(AuditIntegrityError):
        verify_audit_export(stage, key_resolver=resolver)


@pytest.mark.parametrize(
    ("limit_name", "limit_value"),
    [("AUDIT_EXPORT_MAX_DELIVERED_FILES", 5), ("AUDIT_EXPORT_MAX_DELIVERED_BYTES", 1)],
)
def test_portable_csv_bundle_verifier_owned_limits_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit_value: int,
) -> None:
    snapshot, _manifest_bytes = _snapshot(signed=True)
    stage = _stage(_prepare(tmp_path / "audit", snapshot))
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    assert verify_audit_export(stage, key_resolver=resolver).authenticated is True

    monkeypatch.setattr(verifier_module, limit_name, limit_value)
    with pytest.raises(AuditIntegrityError):
        verify_audit_export(stage, key_resolver=resolver)


def test_prepare_refuses_staging_tree_changed_during_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = bundle_effects._rename_noreplace_at

    def rename_then_change(parent_fd: int, source_name: str, destination_name: str) -> None:
        original(parent_fd, source_name, destination_name)
        if destination_name.endswith(".bundle-stage"):
            directory_fd = os.open(destination_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                file_fd = os.open("run.csv", os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    os.write(file_fd, b"changed")
                finally:
                    os.close(file_fd)
            finally:
                os.close(directory_fd)

    monkeypatch.setattr(bundle_effects, "_rename_noreplace_at", rename_then_change)

    with pytest.raises(bundle_effects.AuditExportBundlePreconditionError):
        _prepare(tmp_path / "audit")
    assert not (tmp_path / "audit").exists()


def test_prepare_parent_replacement_cannot_redirect_or_leak_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    moved_parent = tmp_path / "moved-parent"

    def replace_parent(_building: Path, _staging: Path) -> None:
        parent.rename(moved_parent)
        parent.symlink_to(victim, target_is_directory=True)

    monkeypatch.setattr(bundle_effects, "_before_prepare_install", replace_parent, raising=False)

    with pytest.raises(bundle_effects.AuditExportBundlePreconditionError, match="parent"):
        _prepare(parent / "audit")

    assert parent.is_symlink()
    assert not list(victim.iterdir())
    assert not list(moved_parent.iterdir())


def test_prepare_plan_failure_rolls_back_pinned_stage_not_foreign_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    moved_parent = tmp_path / "moved-parent"
    stage_name = f".audit.elspeth-{EFFECT_ID}.bundle-stage"

    class InjectedPlanFailure(BaseException):
        pass

    def fail_plan(**_values: object) -> None:
        parent.rename(moved_parent)
        parent.symlink_to(victim, target_is_directory=True)
        shutil.copytree(moved_parent / stage_name, victim / stage_name)
        raise InjectedPlanFailure

    monkeypatch.setattr(bundle_effects, "SinkEffectPlan", fail_plan)

    with pytest.raises(InjectedPlanFailure):
        _prepare(parent / "audit")

    assert (victim / stage_name).is_dir()
    assert not (moved_parent / stage_name).exists()


def test_commit_publishes_once_and_exact_existing_converges(tmp_path: Path) -> None:
    plan = _prepare(tmp_path / "audit")
    stage = _stage(plan)
    target = _target(plan)
    shutil.copytree(stage, target)

    result = bundle_effects.commit_audit_export_bundle(plan)

    assert result.descriptor == plan.expected_descriptor
    assert result.accepted_ordinals == ()
    assert result.diverted_ordinals == ()
    assert target.is_dir()
    assert not stage.exists()
    assert (
        bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv").kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    )


@pytest.mark.parametrize(
    ("seam", "expected"),
    [
        ("_before_rename", SinkEffectReconcileKind.NOT_APPLIED),
        ("_after_rename_before_bundle_fsync", SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR),
        ("_after_bundle_fsync_before_parent_fsync", SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR),
        ("_after_parent_fsync_before_return", SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR),
    ],
)
def test_each_crash_seam_reconciles_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam: str,
    expected: SinkEffectReconcileKind,
) -> None:
    plan = _prepare(tmp_path / "audit")

    class InjectedCrash(BaseException):
        pass

    def crash(*_args: object) -> None:
        raise InjectedCrash

    monkeypatch.setattr(bundle_effects, seam, crash)
    with pytest.raises(InjectedCrash):
        bundle_effects.commit_audit_export_bundle(plan)
    assert bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv").kind is expected


@pytest.mark.parametrize("seam", ["_before_rename", "_after_rename_before_bundle_fsync"])
def test_commit_parent_replacement_cannot_redirect_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam: str,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    plan = _prepare(parent / "audit")
    moved_parent = tmp_path / "moved-parent"

    def replace_parent(*_paths: Path) -> None:
        parent.rename(moved_parent)
        parent.symlink_to(victim, target_is_directory=True)

    monkeypatch.setattr(bundle_effects, seam, replace_parent)

    with pytest.raises(bundle_effects.AuditExportBundlePreconditionError, match="parent"):
        bundle_effects.commit_audit_export_bundle(plan)

    assert not (victim / "audit").exists()
    assert bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv").kind is SinkEffectReconcileKind.UNKNOWN


@pytest.mark.parametrize("mutation", ["extra", "missing", "changed_manifest", "symlink", "case_alias"])
def test_divergent_existing_tree_is_unknown_and_never_replaced(tmp_path: Path, mutation: str) -> None:
    plan = _prepare(tmp_path / "audit")
    target = _target(plan)
    shutil.copytree(_stage(plan), target)
    if mutation == "extra":
        (target / "extra.csv").write_text("unexpected", encoding="utf-8")
    elif mutation == "missing":
        (target / "run.csv").unlink()
    elif mutation == "changed_manifest":
        (target / "audit_manifest.v2.json").write_bytes(b"{}")
    elif mutation == "symlink":
        (target / "node.csv").unlink()
        (target / "node.csv").symlink_to(target / "run.csv")
    else:
        (target / "RUN.CSV").write_text("alias", encoding="utf-8")

    with pytest.raises(bundle_effects.AuditExportBundleCollisionError):
        bundle_effects.commit_audit_export_bundle(plan)
    assert bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv").kind is SinkEffectReconcileKind.UNKNOWN


def test_reordered_durable_manifest_is_tier_one_corruption(tmp_path: Path) -> None:
    plan = _prepare(tmp_path / "audit")
    changed = dict(plan.safe_evidence)
    changed["files"] = list(reversed(list(plan.safe_evidence["files"])))
    tampered = replace(plan, safe_evidence=changed)

    with pytest.raises(bundle_effects.AuditExportBundlePreconditionError):
        bundle_effects.reconcile_audit_export_bundle(tampered, plugin_name="csv")


@pytest.mark.parametrize(
    "record_type",
    ["../escape", "folder/name", "AUDIT_MANIFEST.V2.JSON"],
)
def test_reserved_manifest_and_unsafe_generated_names_fail_before_publication(tmp_path: Path, record_type: str) -> None:
    snapshot, _manifest = _snapshot(({"record_type": record_type, "value": 1},))
    target = tmp_path / "audit"

    with pytest.raises(bundle_effects.AuditExportBundleInputError):
        _prepare(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        ("duplicate", bundle_effects.AuditExportBundleInputError),
        ("missing", KeyError),
        ("tampered", ValueError),
    ],
)
def test_duplicate_or_corrupt_final_manifest_fails_at_its_own_tier(
    tmp_path: Path,
    failure: str,
    error_type: type[BaseException],
) -> None:
    record_type = "manifest" if failure == "duplicate" else "run"
    snapshot, objects = _forged_snapshot({"record_type": record_type, "value": 1})
    if failure == "missing":
        objects.pop(snapshot.signed_manifest.content_ref)
    elif failure == "tampered":
        objects[snapshot.signed_manifest.content_ref] = json.dumps({"record_type": "manifest"}).encode()
    target = tmp_path / "audit"

    with pytest.raises(error_type):
        _prepare(target, snapshot)
    assert not target.exists()
    assert not list(tmp_path.glob(".*.building-*"))


def test_verified_manifest_reader_programmer_fault_escapes_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, _manifest = _snapshot()

    def fail_reader(_reader: object) -> bytes:
        raise AssertionError("verified reader contract fault")

    monkeypatch.setattr(type(snapshot.reader), "read_verified_signed_manifest", fail_reader)

    with pytest.raises(AssertionError, match="verified reader contract fault"):
        _prepare(tmp_path / "audit", snapshot)


def test_private_csv_spool_corruption_is_tier_one_and_output_files_use_fd_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_path_chmod(_path: Path, _mode: int) -> None:
        raise AssertionError("path-based chmod is forbidden")

    monkeypatch.setattr(os, "chmod", reject_path_chmod)
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        owned_names: list[str] = []
        spool = bundle_effects._RecordSpool("run.csv", io.StringIO("[]\n"), set())
        with pytest.raises(bundle_effects.AuditExportBundlePreconditionError, match="private spool"):
            bundle_effects._write_csv_file_at(
                directory_fd, "run.csv", spool, owned_names, bundle_effects._BundleStorageAdmission(tmp_path / "audit", 0)
            )

        entry = bundle_effects._write_exact_file_at(
            directory_fd, "audit_manifest.v2.json", b"{}", owned_names, bundle_effects._BundleStorageAdmission(tmp_path / "audit", 0)
        )
    finally:
        os.close(directory_fd)

    assert entry.relative_path == "audit_manifest.v2.json"
    assert stat.S_IMODE((tmp_path / entry.relative_path).stat().st_mode) == 0o600


def test_output_hash_rejects_file_replacement_after_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_hash = bundle_effects._hash_regular_file_at

    def replace_before_hash(directory_fd: int, name: str, *identity: os.stat_result) -> tuple[str, int]:
        os.rename(name, f"{name}.original", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        replacement_fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            os.write(replacement_fd, b"replacement")
        finally:
            os.close(replacement_fd)
        return original_hash(directory_fd, name, *identity)

    monkeypatch.setattr(bundle_effects, "_hash_regular_file_at", replace_before_hash)
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with pytest.raises(bundle_effects.AuditExportBundlePreconditionError, match="changed"):
            bundle_effects._write_exact_file_at(
                directory_fd, "audit_manifest.v2.json", b"original", [], bundle_effects._BundleStorageAdmission(tmp_path / "audit", 0)
            )
    finally:
        os.close(directory_fd)


@pytest.mark.parametrize("failure_name", ["node.csv", bundle_effects.AUDIT_MANIFEST_NAME])
def test_prepare_removes_owned_file_when_writer_fails_after_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_name: str,
) -> None:
    original_hash = bundle_effects._hash_regular_file_at

    class InjectedWriterFailure(OSError):
        pass

    def fail_selected_hash(
        directory_fd: int,
        name: str,
        expected_identity: os.stat_result,
    ) -> tuple[str, int]:
        if name == failure_name:
            observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            assert observed.st_dev == expected_identity.st_dev
            assert observed.st_ino == expected_identity.st_ino
            raise InjectedWriterFailure("injected failure after owned file creation")
        return original_hash(directory_fd, name, expected_identity)

    monkeypatch.setattr(bundle_effects, "_hash_regular_file_at", fail_selected_hash)

    with pytest.raises(InjectedWriterFailure, match="after owned file creation"):
        _prepare(tmp_path / "audit")

    assert not list(tmp_path.iterdir())


def test_casefold_filename_collision_fails_before_publication(tmp_path: Path) -> None:
    snapshot, _manifest = _snapshot(
        (
            {"record_type": "Run", "value": 1},
            {"record_type": "run", "value": 2},
        )
    )
    with pytest.raises(bundle_effects.AuditExportBundleInputError, match="case-fold"):
        _prepare(tmp_path / "audit", snapshot)
    assert not (tmp_path / "audit").exists()


def test_verified_audit_record_missing_record_type_is_tier_one_corruption(tmp_path: Path) -> None:
    snapshot, _objects = _forged_snapshot({"value": 1})

    with pytest.raises(KeyError, match="record_type"):
        _prepare(tmp_path / "audit", snapshot)


def test_stale_sweep_removes_crashed_building_trees_and_probes_but_not_staging(tmp_path: Path) -> None:
    stale_building = tmp_path / f".audit.elspeth-{EFFECT_ID}.building-abc123"
    stale_building.mkdir()
    (stale_building / "runs.csv").write_bytes(b"record_type\n")
    fresh_building = tmp_path / f".audit.elspeth-{'f' * 64}.building-def456"
    fresh_building.mkdir()
    stale_probe = tmp_path / ".elspeth-bundle-probe-old-source"
    stale_probe.mkdir()
    stale_staging = tmp_path / f".audit.elspeth-{EFFECT_ID}.bundle-stage"
    stale_staging.mkdir()
    old = time.time() - 2 * 60 * 60
    for path in (stale_building, stale_probe, stale_staging):
        os.utime(path, (old, old))

    removed = bundle_effects.cleanup_stale_audit_export_bundle_scratch(tmp_path)

    assert removed == 2
    assert not stale_building.exists()
    assert not stale_probe.exists()
    assert fresh_building.exists()
    assert stale_staging.exists()


def test_stale_sweep_parent_replacement_cannot_delete_foreign_scratch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    moved_parent = tmp_path / "moved-parent"
    scratch_name = f".audit.elspeth-{EFFECT_ID}.building-abc123"
    original_scratch = parent / scratch_name
    original_scratch.mkdir()
    (original_scratch / "owned").write_text("owned", encoding="utf-8")
    foreign_scratch = victim / scratch_name
    foreign_scratch.mkdir()
    (foreign_scratch / "foreign").write_text("foreign", encoding="utf-8")
    old = time.time() - 2 * 60 * 60
    os.utime(original_scratch, (old, old))
    os.utime(foreign_scratch, (old, old))

    def replace_parent(_parent: Path, candidate_name: str) -> None:
        if candidate_name == scratch_name:
            parent.rename(moved_parent)
            parent.symlink_to(victim, target_is_directory=True)

    monkeypatch.setattr(bundle_effects, "_before_stale_scratch_remove", replace_parent, raising=False)

    removed = bundle_effects.cleanup_stale_audit_export_bundle_scratch(parent)

    assert removed == 1
    assert parent.is_symlink()
    assert not (moved_parent / scratch_name).exists()
    assert (foreign_scratch / "foreign").read_text(encoding="utf-8") == "foreign"


def test_preflight_sweeps_stale_crashed_building_trees(tmp_path: Path) -> None:
    stale_building = tmp_path / f".audit.elspeth-{EFFECT_ID}.building-abc123"
    stale_building.mkdir()
    old = time.time() - 2 * 60 * 60
    os.utime(stale_building, (old, old))

    bundle_effects.preflight_audit_export_bundle(tmp_path / "audit")

    assert not stale_building.exists()


def test_preflight_exercises_linux_noreplace_and_fsync_without_target_publication(tmp_path: Path) -> None:
    target = tmp_path / "audit"
    result = bundle_effects.preflight_audit_export_bundle(target)

    assert result.target_path == str(target.absolute())
    assert result.filesystem_magic in bundle_effects.SUPPORTED_LOCAL_FILESYSTEM_MAGIC
    assert not target.exists()
    assert not list(tmp_path.glob(".elspeth-bundle-probe-*"))


def test_preflight_rejects_non_linux_before_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    target = tmp_path / "audit"
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="Linux"):
        bundle_effects.preflight_audit_export_bundle(target)
    assert not target.exists()


@pytest.mark.parametrize("flag_name", ["O_DIRECTORY", "O_NOFOLLOW"])
def test_preflight_requires_no_follow_directory_open_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag_name: str,
) -> None:
    monkeypatch.delattr(os, flag_name)
    target = tmp_path / "audit"

    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match=flag_name):
        bundle_effects.preflight_audit_export_bundle(target)

    assert not target.exists()
    assert not list(tmp_path.glob(".elspeth-bundle-probe-*"))


def test_preflight_rejects_enosys_unsupported_statfs_cross_device_and_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "audit"

    monkeypatch.setattr(bundle_effects, "_statfs_type", lambda _path: 0xDEADBEEF)
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="filesystem"):
        bundle_effects.preflight_audit_export_bundle(target)

    monkeypatch.setattr(bundle_effects, "_statfs_type", lambda _path: next(iter(bundle_effects.SUPPORTED_LOCAL_FILESYSTEM_MAGIC)))
    devices = iter((1, 2))
    monkeypatch.setattr(bundle_effects, "_device_id", lambda _path: next(devices))
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="same device"):
        bundle_effects.preflight_audit_export_bundle(target)

    monkeypatch.setattr(bundle_effects, "_device_id", lambda _path: 1)

    def enosys(_source: Path, _destination: Path) -> None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))

    monkeypatch.setattr(bundle_effects, "_rename_noreplace", enosys)
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="renameat2"):
        bundle_effects.preflight_audit_export_bundle(target)

    monkeypatch.undo()

    def fsync_failure(_path: Path) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(bundle_effects, "_fsync_regular_file", fsync_failure)
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="fsync"):
        bundle_effects.preflight_audit_export_bundle(target)
    assert not target.exists()


@pytest.mark.parametrize("barrier", ["bundle_directory", "parent_directory"])
def test_preflight_rejects_each_directory_fsync_barrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    barrier: str,
) -> None:
    original = bundle_effects._fsync_directory

    def fail_selected(path: Path) -> None:
        if barrier == "bundle_directory" and path.name.endswith("-destination"):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        if barrier == "parent_directory" and path == tmp_path:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        original(path)

    monkeypatch.setattr(bundle_effects, "_fsync_directory", fail_selected)
    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="fsync"):
        bundle_effects.preflight_audit_export_bundle(tmp_path / "audit")
    assert not list(tmp_path.glob(".elspeth-bundle-probe-*"))


def test_preflight_rejects_symlink_path_component(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)

    with pytest.raises(bundle_effects.AuditExportBundlePreflightError, match="symlink"):
        bundle_effects.preflight_audit_export_bundle(alias / "audit")


def test_stale_sweep_surfaces_unusable_parent(tmp_path: Path) -> None:
    """A parent that cannot be pinned propagates instead of reading as a clean sweep.

    The old handlers converted pin/enumeration failure into 0 — indistinguishable
    from a successful sweep that found nothing. ``preflight_audit_export_bundle``
    converts this raise into its typed preflight failure.
    """
    with pytest.raises(OSError):
        bundle_effects.cleanup_stale_audit_export_bundle_scratch(tmp_path / "missing")
