"""Immutable audit-export snapshot registry persistence and capability binding."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast
from weakref import WeakSet

from sqlalchemy import and_, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.advisory_locks import ELSPETH_AUDIT_EXPORT_LOCK_CLASSID
from elspeth.contracts.audit import AuditExportSnapshot, AuditExportSnapshotChunk
from elspeth.contracts.audit_export import (
    AUDIT_EXPORT_COMPARTMENT_EXPORTER_VERSION,
    AUDIT_EXPORT_DERIVATION_VERSION,
    AuditExportAuthEventCoverageValidator,
    AuditExportContentDescriptor,
    AuditExportContentStoreResolver,
    AuditExportSnapshotCandidate,
    AuditExportSnapshotReadLimits,
    AuditExportSnapshotRegistryKey,
    AuditExportSnapshotWinner,
    C,
    ClosedAuditExportJSON,
    H,
    RegisteredAuditExportContent,
)
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, canonical_json_loads
from elspeth.contracts.sink_effects import (
    AuditExportSignedManifestInput,
    AuditExportSigningMode,
    AuditExportSnapshotChunkInput,
    SinkEffectAuditExportSnapshotInput,
    _create_restricted_audit_export_snapshot_reader,
)
from elspeth.core.landscape.model_loaders import AuditExportSnapshotChunkLoader, _AuditExportSnapshotRowLoader
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import audit_export_snapshot_chunks_table, audit_export_snapshots_table

if TYPE_CHECKING:
    from collections.abc import Callable

    from elspeth.core.landscape.database import Tier1Engine

_LOWER_HEX_64 = re.compile(r"[0-9a-f]{64}\Z")


def _expect_graph_value(observed: object, expected: object, field_name: str) -> None:
    if observed != expected:
        raise AuditIntegrityError(f"audit-export snapshot {field_name} is not derived from its registered bytes")


def _verify_snapshot_graph(
    snapshot: AuditExportSnapshot,
    chunks: tuple[AuditExportSnapshotChunk, ...],
    *,
    resolve_registered: Callable[[str], bytes],
    signed_manifest_verifier: Callable[[bytes, AuditExportSignedManifestInput], None],
    record_signature_verifier: Callable[[bytes, str], None] | None,
) -> None:
    """Recompute the complete cryptographic graph from registered bytes."""

    if snapshot.exporter_version != AUDIT_EXPORT_COMPARTMENT_EXPORTER_VERSION:
        raise AuditIntegrityError("audit-export snapshot exporter_version must be landscape-exporter-auth-v2")

    snapshot_chunks: list[dict[str, ClosedAuditExportJSON]] = []
    chain = hashlib.sha256()
    cumulative_records = 0
    cumulative_bytes = 0
    coverage = AuditExportAuthEventCoverageValidator(_timestamp(snapshot.source_completed_at))
    for chunk in chunks:
        content = resolve_registered(chunk.content_ref)
        content_hash = H(content)
        _expect_graph_value(content_hash, chunk.content_hash, f"chunk {chunk.ordinal} content_hash")
        _expect_graph_value(len(content), chunk.size_bytes, f"chunk {chunk.ordinal} size_bytes")
        if not content.endswith(b"\n"):
            raise AuditIntegrityError(f"audit-export snapshot chunk {chunk.ordinal} does not end on a complete record frame")
        record_count = 0
        for frame in content.splitlines(keepends=True):
            if not frame.endswith(b"\n") or frame == b"\n":
                raise AuditIntegrityError(f"audit-export snapshot chunk {chunk.ordinal} contains an incomplete record frame")
            try:
                # Frames are canonical_json bytes; read them with its inverse so
                # an integral double beyond 2**53 re-encodes byte-identically.
                emitted = canonical_json_loads(frame[:-1])
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AuditIntegrityError(f"audit-export snapshot chunk {chunk.ordinal} contains invalid JSON") from exc
            if type(emitted) is not dict or ("record_type" in emitted and emitted["record_type"] == "manifest"):
                raise AuditIntegrityError(f"audit-export snapshot chunk {chunk.ordinal} contains an invalid data record")
            if canonical_json(emitted).encode("utf-8") + b"\n" != frame:
                raise AuditIntegrityError(f"audit-export snapshot chunk {chunk.ordinal} contains non-canonical record bytes")
            if "signature" in emitted:
                signature = emitted.pop("signature")
            else:
                signature = None
            unsigned_bytes = canonical_json(emitted).encode("utf-8")
            if snapshot.signing_mode is AuditExportSigningMode.UNSIGNED:
                if signature is not None:
                    raise AuditIntegrityError("unsigned audit-export snapshot contains a record signature")
                chain.update(hashlib.sha256(unsigned_bytes).hexdigest().encode("ascii"))
            else:
                if type(signature) is not str or _LOWER_HEX_64.fullmatch(signature) is None:
                    raise AuditIntegrityError("signed audit-export snapshot contains an invalid record signature")
                if record_signature_verifier is None:
                    raise AuditIntegrityError("signed audit-export snapshot requires a record-signature verifier")
                try:
                    record_signature_verifier(unsigned_bytes, signature)
                except AuditIntegrityError:
                    raise
                except Exception as exc:
                    raise AuditIntegrityError("audit-export snapshot record HMAC verification failed") from exc
                chain.update(signature.encode("ascii"))
            try:
                coverage.observe(emitted)
            except (TypeError, ValueError, KeyError) as exc:
                raise AuditIntegrityError("audit-export snapshot auth event coverage is invalid") from exc
            record_count += 1
        _expect_graph_value(record_count, chunk.record_count, f"chunk {chunk.ordinal} record_count")
        cumulative_records += record_count
        cumulative_bytes += len(content)
        _expect_graph_value(cumulative_records, chunk.cumulative_records, f"chunk {chunk.ordinal} cumulative_records")
        _expect_graph_value(cumulative_bytes, chunk.cumulative_bytes, f"chunk {chunk.ordinal} cumulative_bytes")
        snapshot_chunks.append(
            {
                "content_hash": content_hash,
                "cumulative_bytes": cumulative_bytes,
                "cumulative_records": cumulative_records,
                "ordinal": chunk.ordinal,
                "record_count": record_count,
                "size_bytes": len(content),
            }
        )

    try:
        coverage.finish()
    except ValueError as exc:
        raise AuditIntegrityError("audit-export snapshot auth event coverage is invalid") from exc
    _expect_graph_value(coverage.public_config_hash, snapshot.public_export_config_hash, "public_export_config_hash")

    public_key_payload: dict[str, ClosedAuditExportJSON] = {
        "export_format": snapshot.export_format.value,
        "exporter_version": snapshot.exporter_version,
        "public_export_config_hash": snapshot.public_export_config_hash,
        "serialization_version": snapshot.serialization_version,
        "signer_key_id": snapshot.signer_key_id,
        "signing_mode": snapshot.signing_mode.value,
        "source_run_id": snapshot.source_run_id,
    }
    registry_key_hash = H(C("audit-export-registry-key-v1", public_key_payload))
    _expect_graph_value(registry_key_hash, snapshot.registry_key_hash, "registry_key_hash")
    snapshot_content: dict[str, ClosedAuditExportJSON] = {
        "chunking_algorithm_version": snapshot.chunking_algorithm_version,
        "chunks": cast(list[ClosedAuditExportJSON], snapshot_chunks),
        "record_count": cumulative_records,
        "serialization_version": snapshot.serialization_version,
        "total_bytes": cumulative_bytes,
    }
    snapshot_hash = H(C("audit-export-snapshot-content-v1", snapshot_content))
    snapshot_id_payload: dict[str, ClosedAuditExportJSON] = {
        "registry_key_hash": registry_key_hash,
        "snapshot_hash": snapshot_hash,
    }
    snapshot_id = H(C("audit-export-snapshot-id-v1", snapshot_id_payload))
    _expect_graph_value(snapshot_hash, snapshot.snapshot_hash, "snapshot_hash")
    _expect_graph_value(snapshot_id, snapshot.snapshot_id, "snapshot_id")

    manifest_chunks: list[dict[str, ClosedAuditExportJSON]] = []
    predecessor: str | None = None
    for chunk, summary in zip(chunks, snapshot_chunks, strict=True):
        predecessor_object: dict[str, ClosedAuditExportJSON] = (
            {"kind": "genesis"} if predecessor is None else {"hash": predecessor, "kind": "chunk_seal"}
        )
        seal_payload: dict[str, ClosedAuditExportJSON] = {
            "chunking_algorithm_version": snapshot.chunking_algorithm_version,
            "content_hash": summary["content_hash"],
            "content_ref": chunk.content_ref,
            "cumulative_bytes": summary["cumulative_bytes"],
            "cumulative_records": summary["cumulative_records"],
            "derivation_version": AUDIT_EXPORT_DERIVATION_VERSION,
            "ordinal": chunk.ordinal,
            "predecessor": predecessor_object,
            "record_count": summary["record_count"],
            "serialization_version": snapshot.serialization_version,
            "size_bytes": summary["size_bytes"],
            "snapshot_id": snapshot_id,
        }
        seal_hash = H(C("audit-export-chunk-seal-v1", seal_payload))
        _expect_graph_value(chunk.predecessor_seal_hash, predecessor, f"chunk {chunk.ordinal} predecessor seal")
        _expect_graph_value(chunk.chunk_seal_hash, seal_hash, f"chunk {chunk.ordinal} chunk seal")
        manifest_chunks.append(
            {
                "chunk_seal_hash": seal_hash,
                "content_hash": summary["content_hash"],
                "content_ref": chunk.content_ref,
                "cumulative_bytes": summary["cumulative_bytes"],
                "cumulative_records": summary["cumulative_records"],
                "ordinal": chunk.ordinal,
                "predecessor_seal_hash": predecessor,
                "record_count": summary["record_count"],
                "size_bytes": summary["size_bytes"],
            }
        )
        predecessor = seal_hash
    assert predecessor is not None
    manifest_payload: dict[str, ClosedAuditExportJSON] = {
        "chunk_count": len(chunks),
        "chunks": cast(list[ClosedAuditExportJSON], manifest_chunks),
        "record_count": cumulative_records,
        "snapshot_id": snapshot_id,
        "total_bytes": cumulative_bytes,
    }
    manifest_hash = H(C("audit-export-manifest-v1", manifest_payload))
    _expect_graph_value(manifest_hash, snapshot.manifest_hash, "manifest_hash")
    _expect_graph_value(predecessor, snapshot.last_chunk_seal_hash, "last_chunk_seal_hash")
    snapshot_seal_payload: dict[str, ClosedAuditExportJSON] = {
        "chunk_count": len(chunks),
        "chunking_algorithm_version": snapshot.chunking_algorithm_version,
        "exported_at": _timestamp(snapshot.exported_at),
        "last_chunk_seal_hash": predecessor,
        "manifest_hash": manifest_hash,
        "per_chunk_byte_limit": snapshot.per_chunk_byte_limit,
        "per_chunk_record_limit": snapshot.per_chunk_record_limit,
        "record_count": cumulative_records,
        "registry_key_hash": registry_key_hash,
        "snapshot_hash": snapshot_hash,
        "snapshot_id": snapshot_id,
        "source_completed_at": _timestamp(snapshot.source_completed_at),
        "source_run_id": snapshot.source_run_id,
        "source_status": snapshot.source_status.value,
        "total_bytes": cumulative_bytes,
    }
    snapshot_seal_hash = H(C("audit-export-snapshot-seal-v1", snapshot_seal_payload))
    _expect_graph_value(snapshot_seal_hash, snapshot.snapshot_seal_hash, "snapshot_seal_hash")
    final_hash = chain.hexdigest()
    _expect_graph_value(final_hash, snapshot.final_hash, "final_hash")
    expected_chain = (
        "sha256_concat_record_sha256_v1"
        if snapshot.signing_mode is AuditExportSigningMode.UNSIGNED
        else "sha256_concat_hmac_sha256_signatures_v1"
    )
    _expect_graph_value(snapshot.record_chain_algorithm, expected_chain, "record_chain_algorithm")
    final_core: dict[str, ClosedAuditExportJSON] = {
        "chunk_count": len(chunks),
        "derivation_version": AUDIT_EXPORT_DERIVATION_VERSION,
        "export_format": snapshot.export_format.value,
        "exported_at": _timestamp(snapshot.exported_at),
        "final_hash": final_hash,
        "hash_algorithm": "sha256",
        "last_chunk_seal_hash": predecessor,
        "manifest_hash": manifest_hash,
        "record_chain_algorithm": expected_chain,
        "record_count": cumulative_records,
        "record_type": "manifest",
        "registry_key_hash": registry_key_hash,
        "run_id": snapshot.source_run_id,
        "schema": snapshot.signed_manifest_schema,
        "signature_algorithm": snapshot.signing_mode.value,
        "signature_key_id": snapshot.signer_key_id,
        "snapshot_hash": snapshot_hash,
        "snapshot_id": snapshot_id,
        "snapshot_seal_hash": snapshot_seal_hash,
        "source_completed_at": _timestamp(snapshot.source_completed_at),
        "source_status": snapshot.source_status.value,
        "total_bytes": cumulative_bytes,
    }
    manifest_bytes = resolve_registered(snapshot.signed_manifest_ref)
    expected_manifest_bytes = canonical_json({**final_core, "signature": snapshot.signature_hex}).encode("utf-8")
    _expect_graph_value(manifest_bytes, expected_manifest_bytes, "signed manifest bytes")
    _expect_graph_value(H(manifest_bytes), snapshot.signed_manifest_hash, "signed_manifest_hash")
    _expect_graph_value(len(manifest_bytes), snapshot.signed_manifest_size_bytes, "signed_manifest_size_bytes")
    descriptor = AuditExportSignedManifestInput(
        content_ref=snapshot.signed_manifest_ref,
        content_hash=snapshot.signed_manifest_hash,
        size_bytes=snapshot.signed_manifest_size_bytes,
        manifest_schema=snapshot.signed_manifest_schema,
        derivation_version=snapshot.derivation_version,
        signature_algorithm=snapshot.signing_mode,
        signature_key_id=snapshot.signer_key_id,
        record_chain_algorithm=snapshot.record_chain_algorithm,
        final_hash=snapshot.final_hash,
        signature=snapshot.signature_hex,
    )
    try:
        signed_manifest_verifier(manifest_bytes, descriptor)
    except AuditIntegrityError:
        raise
    except Exception as exc:
        raise AuditIntegrityError("audit-export snapshot final-manifest signature verification failed") from exc


def _validate_snapshot_limits(
    snapshot: AuditExportSnapshot,
    chunks: tuple[AuditExportSnapshotChunk, ...],
    limits: AuditExportSnapshotReadLimits,
) -> None:
    if snapshot.total_bytes > limits.max_total_bytes:
        raise ValueError("snapshot exceeds configured reader limits: total_bytes")
    if snapshot.record_count > limits.max_total_records:
        raise ValueError("snapshot exceeds configured reader limits: record_count")
    if snapshot.chunk_count > limits.max_chunks:
        raise ValueError("snapshot exceeds configured reader limits: chunk_count")
    for chunk in chunks:
        if chunk.size_bytes > limits.max_chunk_bytes:
            raise ValueError("snapshot exceeds configured reader limits: chunk size_bytes")
        if chunk.record_count > limits.max_chunk_records:
            raise ValueError("snapshot exceeds configured reader limits: chunk record_count")


def _registered_content_resolver(
    snapshot: AuditExportSnapshot,
    chunks: tuple[AuditExportSnapshotChunk, ...],
    content_store_resolver: AuditExportContentStoreResolver,
    check_export_authority: Callable[[], None] | None,
) -> Callable[[str], bytes]:
    store = content_store_resolver.resolve(snapshot.content_store_id)
    descriptors = {
        chunk.content_ref: AuditExportContentDescriptor(
            content_ref=chunk.content_ref,
            content_hash=chunk.content_hash,
            size_bytes=chunk.size_bytes,
            object_kind="data_chunk",
        )
        for chunk in chunks
    }
    descriptors[snapshot.signed_manifest_ref] = AuditExportContentDescriptor(
        content_ref=snapshot.signed_manifest_ref,
        content_hash=snapshot.signed_manifest_hash,
        size_bytes=snapshot.signed_manifest_size_bytes,
        object_kind="final_manifest",
    )

    def resolve_registered(content_ref: str) -> bytes:
        try:
            descriptor = descriptors[content_ref]
        except KeyError as exc:  # pragma: no cover - callers use registered refs only
            raise AuditIntegrityError("restricted snapshot reader requested an unregistered content reference") from exc
        registration = RegisteredAuditExportContent(
            snapshot_id=snapshot.snapshot_id,
            content_store_id=snapshot.content_store_id,
            namespace=store.namespace,
            descriptor=descriptor,
        )
        if check_export_authority is not None:
            check_export_authority()
        reader = store.open_registered(registration)
        # A bound reader may defer all storage I/O until read().
        if check_export_authority is not None:
            check_export_authority()
        content = reader.read()
        if type(content) is not bytes:
            raise TypeError("bound audit-export content reader must return exact bytes")
        return content

    return resolve_registered


@dataclass(frozen=True, slots=True)
class AuditExportSnapshotRegistration:
    winner: AuditExportSnapshotWinner
    inserted: bool

    def __post_init__(self) -> None:
        if type(self.winner) is not AuditExportSnapshotWinner:
            raise TypeError("winner must be exact AuditExportSnapshotWinner")
        if type(self.inserted) is not bool:
            raise TypeError("inserted must be exact bool")


_VERIFICATION_PROOF: Final = object()


@dataclass(frozen=True, slots=True, eq=False, weakref_slot=True)
class VerifiedAuditExportCandidate:
    """Proof-carrying candidate produced only by ``verify_candidate``.

    Registration accepts exactly this carrier, so the expensive content
    reread/hash/parse verification can run outside the short write/CAS
    transaction without ever letting an unverified candidate reach the
    registry (fail-closed).
    """

    candidate: AuditExportSnapshotCandidate
    _proof: object = None

    def __post_init__(self) -> None:
        if type(self.candidate) is not AuditExportSnapshotCandidate:
            raise TypeError("candidate must be exact AuditExportSnapshotCandidate")
        if self._proof is not _VERIFICATION_PROOF:
            raise TypeError("VerifiedAuditExportCandidate is only produced by AuditExportSnapshotRepository.verify_candidate")


def _snapshot_values(snapshot: AuditExportSnapshot) -> dict[str, object]:
    return {
        "snapshot_id": snapshot.snapshot_id,
        "source_run_id": snapshot.source_run_id,
        "source_status": snapshot.source_status.value,
        "source_completed_at": snapshot.source_completed_at,
        "exported_at": snapshot.exported_at,
        "registry_key_hash": snapshot.registry_key_hash,
        "exporter_version": snapshot.exporter_version,
        "serialization_version": snapshot.serialization_version,
        "export_format": snapshot.export_format.value,
        "signing_mode": snapshot.signing_mode.value,
        "signer_key_id": snapshot.signer_key_id,
        "derivation_version": snapshot.derivation_version,
        "public_export_config_hash": snapshot.public_export_config_hash,
        "chunking_algorithm_version": snapshot.chunking_algorithm_version,
        "per_chunk_record_limit": snapshot.per_chunk_record_limit,
        "per_chunk_byte_limit": snapshot.per_chunk_byte_limit,
        "record_count": snapshot.record_count,
        "total_bytes": snapshot.total_bytes,
        "chunk_count": snapshot.chunk_count,
        "terminal_chunk_ordinal": snapshot.terminal_chunk_ordinal,
        "content_store_id": snapshot.content_store_id,
        "manifest_hash": snapshot.manifest_hash,
        "last_chunk_seal_hash": snapshot.last_chunk_seal_hash,
        "snapshot_hash": snapshot.snapshot_hash,
        "snapshot_seal_hash": snapshot.snapshot_seal_hash,
        "signature_hex": snapshot.signature_hex,
        "record_chain_algorithm": snapshot.record_chain_algorithm,
        "final_hash": snapshot.final_hash,
        "signed_manifest_schema": snapshot.signed_manifest_schema,
        "signed_manifest_hash": snapshot.signed_manifest_hash,
        "signed_manifest_ref": snapshot.signed_manifest_ref,
        "signed_manifest_size_bytes": snapshot.signed_manifest_size_bytes,
    }


def _chunk_values(chunk: AuditExportSnapshotChunk) -> dict[str, object]:
    return {
        "snapshot_id": chunk.snapshot_id,
        "ordinal": chunk.ordinal,
        "content_ref": chunk.content_ref,
        "content_hash": chunk.content_hash,
        "size_bytes": chunk.size_bytes,
        "record_count": chunk.record_count,
        "predecessor_seal_hash": chunk.predecessor_seal_hash,
        "cumulative_records": chunk.cumulative_records,
        "cumulative_bytes": chunk.cumulative_bytes,
        "chunk_seal_hash": chunk.chunk_seal_hash,
    }


def _timestamp(value: datetime) -> str:
    # SQLite's DB-API returns a naive datetime for ``DateTime(timezone=True)``;
    # Landscape timestamps are UTC by contract, so restore that lost carrier
    # metadata at the row-decoding boundary. PostgreSQL retains the offset.
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None or value.utcoffset() is None else value.astimezone(UTC)
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _snapshot_comparison_values(snapshot: AuditExportSnapshot) -> tuple[object, ...]:
    # Store provenance belongs to the CAS winner, not to the canonical byte
    # graph. A rotated writer may derive and store the exact same graph under a
    # new store ID and must reuse the prior winner, so content_store_id is the
    # one deliberately omitted field.
    return (
        snapshot.snapshot_id,
        snapshot.source_run_id,
        snapshot.source_status,
        _timestamp(snapshot.source_completed_at),
        _timestamp(snapshot.exported_at),
        snapshot.registry_key_hash,
        snapshot.exporter_version,
        snapshot.serialization_version,
        snapshot.export_format,
        snapshot.signing_mode,
        snapshot.signer_key_id,
        snapshot.derivation_version,
        snapshot.public_export_config_hash,
        snapshot.chunking_algorithm_version,
        snapshot.per_chunk_record_limit,
        snapshot.per_chunk_byte_limit,
        snapshot.record_count,
        snapshot.total_bytes,
        snapshot.chunk_count,
        snapshot.terminal_chunk_ordinal,
        snapshot.manifest_hash,
        snapshot.last_chunk_seal_hash,
        snapshot.snapshot_hash,
        snapshot.snapshot_seal_hash,
        snapshot.signature_hex,
        snapshot.record_chain_algorithm,
        snapshot.final_hash,
        snapshot.signed_manifest_schema,
        snapshot.signed_manifest_hash,
        snapshot.signed_manifest_ref,
        snapshot.signed_manifest_size_bytes,
    )


def _acquire_signer_lineage_authority(conn: Connection, key: AuditExportSnapshotRegistryKey) -> None:
    """Serialize the signer-policy recheck with registry insertion.

    Relocated from the orchestrator (ADR-048): the registry write now opens
    its own leader-fenced transaction, so the lock that guards the recheck
    has to be taken on that connection, inside the repository.

    ``fenced_leader_transaction`` composes ``begin_write``, which on SQLite
    begins ``BEGIN IMMEDIATE`` — the same write-intent transaction
    ``LandscapeDB.write_connection`` opened before, so the SQLite arm's
    premise is unchanged.
    """
    if conn.dialect.name == "sqlite":
        # The fenced transaction already holds BEGIN IMMEDIATE.
        return
    if conn.dialect.name == "postgresql":
        lineage = "\x1f".join((key.source_run_id, key.exporter_version, key.serialization_version, key.export_format.value))
        conn.exec_driver_sql(
            "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))",
            (ELSPETH_AUDIT_EXPORT_LOCK_CLASSID, lineage),
        )
        return
    raise RuntimeError(f"unsupported Landscape backend {conn.dialect.name!r}")


class AuditExportSnapshotRepository:
    """Exact CAS registry and bound-winner construction surface.

    Reads (``find_winner``, ``find_lineage_signer_key_ids``) still take the
    caller's connection, so a long source read and the short winner CAS
    cannot accidentally span content-store I/O. The registry WRITE owns its
    own transaction: it is leader-fenced (ADR-048 §2), and a fence is only a
    fence when the verb opens the transaction whose first statement it is.

    The constructor stores the engine and probes nothing, so this repository
    is safe to build on a read-only Landscape handle for its read verbs; a
    write attempt on such a handle fails at ``begin_write``.
    """

    def __init__(self, engine: Tier1Engine) -> None:
        self._engine = engine
        self._snapshot_loader = _AuditExportSnapshotRowLoader()
        self._chunk_loader = AuditExportSnapshotChunkLoader()
        self._verified_candidates: WeakSet[VerifiedAuditExportCandidate] = WeakSet()

    @staticmethod
    def winner_from_candidate(candidate: AuditExportSnapshotCandidate) -> AuditExportSnapshotWinner:
        if type(candidate) is not AuditExportSnapshotCandidate:
            raise TypeError("candidate must be exact AuditExportSnapshotCandidate")
        return AuditExportSnapshotWinner(snapshot=candidate.snapshot, chunks=candidate.chunks)

    @staticmethod
    def _identity_predicate(key: AuditExportSnapshotRegistryKey):  # type: ignore[no-untyped-def]
        table = audit_export_snapshots_table.c
        return and_(
            table.source_run_id == key.source_run_id,
            table.exporter_version == key.exporter_version,
            table.serialization_version == key.serialization_version,
            table.export_format == key.export_format.value,
            table.signing_mode == key.signing_mode.value,
            table.signer_key_id == key.signer_key_id,
            table.public_export_config_hash == key.public_export_config_hash,
        )

    @staticmethod
    def _assert_exact_key(snapshot: AuditExportSnapshot, key: AuditExportSnapshotRegistryKey) -> None:
        if AuditExportSnapshotRegistryKey.from_snapshot(snapshot) != key:
            raise AuditIntegrityError("audit-export registry key matched a winner with divergent exact shaping fields")

    @staticmethod
    def has_unsupported_version_for_run(connection: Connection, run_id: str) -> bool:
        """Detect historical snapshots before version-scoped v2 lineage lookup."""
        table = audit_export_snapshots_table.c
        row = connection.execute(
            select(table.snapshot_id)
            .where(table.source_run_id == run_id, table.exporter_version != AUDIT_EXPORT_COMPARTMENT_EXPORTER_VERSION)
            .limit(1)
        ).first()
        return row is not None

    def find_winner(
        self,
        connection: Connection,
        key: AuditExportSnapshotRegistryKey,
    ) -> AuditExportSnapshotWinner | None:
        if type(key) is not AuditExportSnapshotRegistryKey:
            raise TypeError("key must be exact AuditExportSnapshotRegistryKey")
        query = select(audit_export_snapshots_table).where(
            or_(
                audit_export_snapshots_table.c.registry_key_hash == key.registry_key_hash,
                self._identity_predicate(key),
            )
        )
        rows = connection.execute(query).fetchmany(2)
        if len(rows) > 1:
            raise AuditIntegrityError("audit-export registry key resolves to multiple immutable winners")
        if not rows:
            return None
        snapshot = self._snapshot_loader.load(rows[0])
        self._assert_exact_key(snapshot, key)
        chunk_rows = connection.execute(
            select(audit_export_snapshot_chunks_table)
            .where(audit_export_snapshot_chunks_table.c.snapshot_id == snapshot.snapshot_id)
            .order_by(audit_export_snapshot_chunks_table.c.ordinal)
        ).fetchall()
        chunks = tuple(self._chunk_loader.load(row) for row in chunk_rows)
        return AuditExportSnapshotWinner(snapshot=snapshot, chunks=chunks)

    def find_lineage_signer_key_ids(
        self,
        connection: Connection,
        key: AuditExportSnapshotRegistryKey,
    ) -> tuple[str, ...]:
        """Return signer identities already sealed for this export lineage."""
        if type(key) is not AuditExportSnapshotRegistryKey:
            raise TypeError("key must be exact AuditExportSnapshotRegistryKey")
        table = audit_export_snapshots_table.c
        rows = connection.execute(
            select(table.signer_key_id)
            .where(
                table.source_run_id == key.source_run_id,
                table.exporter_version == key.exporter_version,
                table.serialization_version == key.serialization_version,
                table.export_format == key.export_format.value,
            )
            .distinct()
            .order_by(table.signer_key_id)
        ).scalars()
        return tuple(rows)

    @staticmethod
    def _assert_candidate_equals_winner(
        candidate: AuditExportSnapshotCandidate,
        winner: AuditExportSnapshotWinner,
    ) -> None:
        if (
            _snapshot_comparison_values(candidate.snapshot) != _snapshot_comparison_values(winner.snapshot)
            or candidate.chunks != winner.chunks
        ):
            raise AuditIntegrityError("same audit-export registry key produced a divergent snapshot candidate")

    def verify_candidate(
        self,
        candidate: AuditExportSnapshotCandidate,
        *,
        content_store_resolver: AuditExportContentStoreResolver,
        limits: AuditExportSnapshotReadLimits,
        signed_manifest_verifier: Callable[[bytes, AuditExportSignedManifestInput], None],
        record_signature_verifier: Callable[[bytes, str], None] | None = None,
        check_export_authority: Callable[[], None] | None = None,
    ) -> VerifiedAuditExportCandidate:
        """Recompute the candidate's cryptographic graph from registered bytes.

        Outside the registry transaction: callers run this expensive content
        reread/hash/parse pass *before* opening the short write/CAS
        transaction, then hand the returned proof carrier to
        :meth:`register_verified_candidate`.
        """
        if type(candidate) is not AuditExportSnapshotCandidate:
            raise TypeError("candidate must be exact AuditExportSnapshotCandidate")
        if type(content_store_resolver) is not AuditExportContentStoreResolver:
            raise TypeError("content_store_resolver must be exact AuditExportContentStoreResolver")
        if type(limits) is not AuditExportSnapshotReadLimits:
            raise TypeError("limits must be exact AuditExportSnapshotReadLimits")
        if not callable(signed_manifest_verifier):
            raise TypeError("signed_manifest_verifier must be callable")
        _validate_snapshot_limits(candidate.snapshot, candidate.chunks, limits)
        candidate_resolver = _registered_content_resolver(
            candidate.snapshot, candidate.chunks, content_store_resolver, check_export_authority
        )
        _verify_snapshot_graph(
            candidate.snapshot,
            candidate.chunks,
            resolve_registered=candidate_resolver,
            signed_manifest_verifier=signed_manifest_verifier,
            record_signature_verifier=record_signature_verifier,
        )
        verified = VerifiedAuditExportCandidate(candidate=candidate, _proof=_VERIFICATION_PROOF)
        self._verified_candidates.add(verified)
        return verified

    def register_candidate(
        self,
        candidate: AuditExportSnapshotCandidate,
        *,
        coordination_token: CoordinationToken,
        assert_signer_rotation_allowed: Callable[[str], None],
        content_store_resolver: AuditExportContentStoreResolver,
        limits: AuditExportSnapshotReadLimits,
        signed_manifest_verifier: Callable[[bytes, AuditExportSignedManifestInput], None],
        record_signature_verifier: Callable[[bytes, str], None] | None = None,
    ) -> AuditExportSnapshotRegistration:
        """Verify then register under this run's leader seat, in one call.

        Prefer :meth:`verify_candidate` + :meth:`register_verified_candidate`
        when the caller can keep the expensive content reread outside the
        fenced write transaction: this combined form runs verification with no
        transaction open, then opens its own fence, so it is a convenience
        rather than a different durability story.

        This verb owns its transaction rather than delegating to
        :meth:`register_verified_candidate`: the registry write is a
        clock-authority boundary, and each public write verb opening its own
        fence over the one shared connection helper keeps the fence's first
        statement provably first for both entry points.
        """
        verified = self.verify_candidate(
            candidate,
            content_store_resolver=content_store_resolver,
            limits=limits,
            signed_manifest_verifier=signed_manifest_verifier,
            record_signature_verifier=record_signature_verifier,
        )
        self._refuse_unproven_registration(verified, coordination_token, assert_signer_rotation_allowed)
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="register_candidate",
        ) as conn:
            return self._register_verified_on(conn, verified, assert_signer_rotation_allowed=assert_signer_rotation_allowed)

    def register_verified_candidate(
        self,
        verified: VerifiedAuditExportCandidate,
        *,
        coordination_token: CoordinationToken,
        assert_signer_rotation_allowed: Callable[[str], None],
    ) -> AuditExportSnapshotRegistration:
        """Leader-fenced write/CAS registration of a verification-proven candidate.

        ADR-048 §2: the run whose export this snapshot is IS
        ``coordination_token.run_id``; a candidate derived from any other run
        is refused before any database effect. ADR-030 §C.4: the
        verify-and-extend epoch fence is the FIRST statement of the write
        transaction, so a deposed export leader's CAS is refused with zero
        mutation and one ``fence_refusal`` event, before the lineage lock,
        the rotation recheck, or the registry insert is reached.

        The signer-lineage lock and the rotation recheck run inside that same
        transaction (they were previously inside the orchestrator's raw
        ``write_connection``), so the policy decision and the insert it
        authorises still cannot be interleaved by another writer.
        ``assert_signer_rotation_allowed`` is the caller's policy — the
        repository holds no export configuration — and is called once per
        signer identity already sealed for this lineage.
        """
        self._refuse_unproven_registration(verified, coordination_token, assert_signer_rotation_allowed)
        with fenced_leader_transaction(
            self._engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="register_verified_candidate",
        ) as conn:
            return self._register_verified_on(conn, verified, assert_signer_rotation_allowed=assert_signer_rotation_allowed)

    def _refuse_unproven_registration(
        self,
        verified: VerifiedAuditExportCandidate,
        coordination_token: CoordinationToken,
        assert_signer_rotation_allowed: Callable[[str], None],
    ) -> None:
        """Every refusal a registration owes BEFORE its fence opens.

        Shared by both public write verbs so neither can drift into opening a
        transaction on an unproven carrier or another run's bytes.
        """
        if type(verified) is not VerifiedAuditExportCandidate or verified not in self._verified_candidates:
            raise TypeError("verified must be exact VerifiedAuditExportCandidate from verify_candidate")
        if not callable(assert_signer_rotation_allowed):
            raise TypeError("assert_signer_rotation_allowed must be callable")
        source_run_id = verified.candidate.snapshot.source_run_id
        if source_run_id != coordination_token.run_id:
            raise AuditIntegrityError(
                f"audit-export snapshot candidate for run {source_run_id!r} presented under a leader token for run "
                f"{coordination_token.run_id!r}; the token's run is the only run an export can register (ADR-048 §2)"
            )

    def _register_verified_on(
        self,
        conn: Connection,
        verified: VerifiedAuditExportCandidate,
        *,
        assert_signer_rotation_allowed: Callable[[str], None],
    ) -> AuditExportSnapshotRegistration:
        """The registry lock, rotation recheck and CAS, on a caller-owned fenced connection.

        Only reachable from the two public verbs above, each of which opens
        exactly one ``fenced_leader_transaction`` and passes its exact
        connection here — so every execution of this DML is inside a proven
        epoch fence.
        """
        candidate = verified.candidate
        key = AuditExportSnapshotRegistryKey.from_snapshot(candidate.snapshot)
        _acquire_signer_lineage_authority(conn, key)
        for existing_signer_key_id in self.find_lineage_signer_key_ids(conn, key):
            assert_signer_rotation_allowed(existing_signer_key_id)
        existing = self.find_winner(conn, key)
        if existing is not None:
            self._assert_candidate_equals_winner(candidate, existing)
            return AuditExportSnapshotRegistration(winner=existing, inserted=False)

        conflict: IntegrityError | None = None
        try:
            with conn.begin_nested():
                conn.execute(
                    audit_export_snapshot_chunks_table.insert(),
                    [_chunk_values(chunk) for chunk in candidate.chunks],
                )
                conn.execute(audit_export_snapshots_table.insert().values(**_snapshot_values(candidate.snapshot)))
        except IntegrityError as exc:
            conflict = exc

        winner = self.find_winner(conn, key)
        if winner is None:
            if conflict is None:
                raise AuditIntegrityError("audit-export registry CAS insert completed without a visible winner")
            raise AuditIntegrityError("audit-export registry CAS collided without an exact reusable winner") from conflict
        self._assert_candidate_equals_winner(candidate, winner)
        return AuditExportSnapshotRegistration(winner=winner, inserted=conflict is None)

    def bind_winner(
        self,
        winner: AuditExportSnapshotWinner,
        *,
        coordination_token: CoordinationToken,
        content_store_resolver: AuditExportContentStoreResolver,
        limits: AuditExportSnapshotReadLimits,
        signed_manifest_verifier: Callable[[bytes, AuditExportSignedManifestInput], None],
        record_signature_verifier: Callable[[bytes, str], None] | None = None,
        check_export_authority: Callable[[], None] | None = None,
    ) -> SinkEffectAuditExportSnapshotInput:
        """Build the sink-effect input for the run the token leads.

        No database effect of its own: this rereads the registered bytes and
        recomputes the whole cryptographic graph. The token is the authority
        under which the export phase runs, and binding a winner belonging to
        a DIFFERENT run under it is a wiring bug, not a recoverable state —
        the reader this returns would publish another run's audit bytes.
        """
        if type(winner) is not AuditExportSnapshotWinner:
            raise TypeError("winner must be exact AuditExportSnapshotWinner")
        if winner.snapshot.source_run_id != coordination_token.run_id:
            raise AuditIntegrityError(
                f"audit-export winner for run {winner.snapshot.source_run_id!r} bound under a leader token for run "
                f"{coordination_token.run_id!r}; the token's run is the only run an export may publish (ADR-048 §2)"
            )
        if type(content_store_resolver) is not AuditExportContentStoreResolver:
            raise TypeError("content_store_resolver must be exact AuditExportContentStoreResolver")
        if type(limits) is not AuditExportSnapshotReadLimits:
            raise TypeError("limits must be exact AuditExportSnapshotReadLimits")
        if not callable(signed_manifest_verifier):
            raise TypeError("signed_manifest_verifier must be callable")

        snapshot = winner.snapshot
        _validate_snapshot_limits(snapshot, winner.chunks, limits)
        chunk_inputs = tuple(
            AuditExportSnapshotChunkInput(
                ordinal=chunk.ordinal,
                content_ref=chunk.content_ref,
                content_hash=chunk.content_hash,
                size_bytes=chunk.size_bytes,
                record_count=chunk.record_count,
            )
            for chunk in winner.chunks
        )
        signed_manifest = AuditExportSignedManifestInput(
            content_ref=snapshot.signed_manifest_ref,
            content_hash=snapshot.signed_manifest_hash,
            size_bytes=snapshot.signed_manifest_size_bytes,
            manifest_schema=snapshot.signed_manifest_schema,
            derivation_version=snapshot.derivation_version,
            signature_algorithm=snapshot.signing_mode,
            signature_key_id=snapshot.signer_key_id,
            record_chain_algorithm=snapshot.record_chain_algorithm,
            final_hash=snapshot.final_hash,
            signature=snapshot.signature_hex,
        )
        resolve_registered = _registered_content_resolver(snapshot, winner.chunks, content_store_resolver, check_export_authority)

        _verify_snapshot_graph(
            snapshot,
            winner.chunks,
            resolve_registered=resolve_registered,
            signed_manifest_verifier=signed_manifest_verifier,
            record_signature_verifier=record_signature_verifier,
        )

        reader = _create_restricted_audit_export_snapshot_reader(
            snapshot_id=snapshot.snapshot_id,
            source_run_id=snapshot.source_run_id,
            registry_key_hash=snapshot.registry_key_hash,
            manifest_hash=snapshot.manifest_hash,
            snapshot_hash=snapshot.snapshot_hash,
            export_format=snapshot.export_format,
            signing_mode=snapshot.signing_mode,
            signer_key_id=snapshot.signer_key_id,
            record_count=snapshot.record_count,
            total_bytes=snapshot.total_bytes,
            serialization_version=snapshot.serialization_version,
            exported_at=_timestamp(snapshot.exported_at),
            source_completed_at=_timestamp(snapshot.source_completed_at),
            source_status=snapshot.source_status.value,
            last_chunk_seal_hash=snapshot.last_chunk_seal_hash,
            snapshot_seal_hash=snapshot.snapshot_seal_hash,
            chunks=chunk_inputs,
            signed_manifest=signed_manifest,
            store_resolver=resolve_registered,
            record_counter=lambda content: content.count(b"\n"),
            signed_manifest_verifier=signed_manifest_verifier,
            max_total_bytes=limits.max_total_bytes,
            max_total_records=limits.max_total_records,
            max_chunks=limits.max_chunks,
            max_chunk_bytes=limits.max_chunk_bytes,
            max_chunk_records=limits.max_chunk_records,
        )
        return SinkEffectAuditExportSnapshotInput(
            snapshot_id=snapshot.snapshot_id,
            source_run_id=snapshot.source_run_id,
            registry_key_hash=snapshot.registry_key_hash,
            manifest_hash=snapshot.manifest_hash,
            snapshot_hash=snapshot.snapshot_hash,
            serialization_version=snapshot.serialization_version,
            export_format=snapshot.export_format,
            signing_mode=snapshot.signing_mode,
            signer_key_id=snapshot.signer_key_id,
            record_count=snapshot.record_count,
            total_bytes=snapshot.total_bytes,
            chunk_count=snapshot.chunk_count,
            chunks=chunk_inputs,
            signed_manifest=signed_manifest,
            reader=reader,
        )


__all__ = [
    "AuditExportSnapshotCandidate",
    "AuditExportSnapshotReadLimits",
    "AuditExportSnapshotRegistration",
    "AuditExportSnapshotRegistryKey",
    "AuditExportSnapshotRepository",
    "AuditExportSnapshotWinner",
    "VerifiedAuditExportCandidate",
]
