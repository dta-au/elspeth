"""Bounded canonical lineage and deterministic sink-effect identities."""

from __future__ import annotations

import math
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from enum import Enum
from hashlib import sha256
from typing import Final, Protocol, cast

from elspeth.contracts.audit_export import (
    C,
    ClosedAuditExportJSON,
    H,
    final_manifest_identity_payload,
    hash_final_manifest_identity_payload,
)
from elspeth.contracts.credential_material import CredentialTraversalPolicy, find_credential_material
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportSigningMode,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectIdentity,
    SinkEffectInputKind,
    SinkEffectMember,
    SinkEffectMemberCandidate,
    SinkEffectMembershipEntry,
    SinkEffectRole,
    SinkEffectRoutingContext,
)

# The target of an effect that is not planned yet.
EMPTY_TARGET_JSON: Final = "{}"
MAX_LINEAGE_DEPTH: Final = 256
MAX_LINEAGE_NODES_PER_MEMBER: Final = 4_096
MAX_LINEAGE_PARENTS: Final = 1_024
MAX_LINEAGE_EVIDENCE_BYTES: Final = 64 * 1024
# Members of one output write whose lineage is read together.
_MEMBER_PAGE: Final = 500
_SAFE_INTEGER_MAX: Final = 9_007_199_254_740_991
_LINEAGE_LIMITS: Final = {
    "depth": MAX_LINEAGE_DEPTH,
    "evidence_bytes": MAX_LINEAGE_EVIDENCE_BYTES,
    "nodes_per_member": MAX_LINEAGE_NODES_PER_MEMBER,
    "parents": MAX_LINEAGE_PARENTS,
}

type LineageStructure = tuple[tuple[int, LineageStructure], ...]


class _Token(Protocol):
    token_id: str
    row_id: str
    run_id: str
    join_group_id: str | None
    lineage_path: tuple[LineageFrame, ...]


class _Row(Protocol):
    row_id: str
    run_id: str
    ingest_sequence: int


class _Parent(Protocol):
    token_id: str
    parent_token_id: str
    ordinal: int


class _LineageQuery(Protocol):
    def get_tokens_by_ids(self, token_ids: Sequence[str]) -> list[_Token]: ...
    def get_token_parents_for_tokens(self, token_ids: Sequence[str]) -> list[_Parent]: ...
    def get_rows_by_ids(self, row_ids: Sequence[str]) -> list[_Row]: ...


class _LineageSource(Protocol):
    query: _LineageQuery


def _audit_error(message: str) -> AuditIntegrityError:
    return AuditIntegrityError(f"Sink effect lineage audit integrity violation: {message}")


def _structure_as_json_value(structure: LineageStructure) -> list[object]:
    return [[ordinal, _structure_as_json_value(parent)] for ordinal, parent in structure]


def _closed_safe_value(value: object, path: str) -> object:
    if value is None or type(value) in (str, bool):
        return value
    if type(value) is int:
        if abs(value) > _SAFE_INTEGER_MAX:
            raise ValueError(f"{path} integer exceeds the canonical safe range")
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} float must be finite")
        return value
    if isinstance(value, Enum):
        raise TypeError(f"{path} enums must be converted to exact wire strings")
    if type(value) is list or type(value) is tuple:
        return [_closed_safe_value(item, f"{path}[]") for item in cast(Sequence[object], value)]
    if type(value) is dict or isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in cast(Mapping[object, object], value).items():
            if type(key) is not str:
                raise TypeError(f"{path} requires exact string keys")
            result[key] = _closed_safe_value(item, f"{path}.{key}")
        return result
    raise TypeError(f"{path} contains unsupported identity value {type(value).__name__}")


# The settings of an output are a finite copy of plain values here, so the detector reads all of them.
# With its limits for foreign data, a table of more than 512 columns would count as a credential.
_WHOLE_VALUE: Final = CredentialTraversalPolicy(
    max_depth=sys.maxsize, max_nodes=sys.maxsize, max_width=sys.maxsize, max_string_bytes=sys.maxsize
)


def _credential_free_hash(tag: str, value: Mapping[str, object], field_name: str) -> str:
    closed = _closed_safe_value(value, field_name)
    if type(closed) is not dict:  # pragma: no cover - Mapping input guarantees this
        raise TypeError(f"{field_name} must be an object")
    if find_credential_material(closed, _WHOLE_VALUE) is not None:
        raise ValueError(f"{field_name} must be credential-free")
    return _labeled_hash(tag, closed)


def compute_sink_effect_target_hash(target_config: Mapping[str, object]) -> str:
    """Return the credential-free identity hash for one publication target."""
    return _credential_free_hash("sink-effect-target-v1", target_config, "target_config")


def _labeled_hash(tag: str, payload: object) -> str:
    return sha256(canonical_json({"payload": payload, "schema": tag}).encode("utf-8")).hexdigest()


class _LineageQueryCache:
    """Reuse source reads within one member batch, without sharing limit state."""

    def __init__(self, query: _LineageQuery) -> None:
        self._query = query
        self._tokens: dict[str, _Token | None] = {}
        self._parents: dict[str, tuple[_Parent, ...]] = {}
        self._rows: dict[str, _Row | None] = {}

    def load(self, token_ids: Sequence[str]) -> None:
        """Read these tokens with their rows and ancestors, a whole level at a time.

        An output write then costs a few reads for each page of its members,
        not a few for each member. Nothing is judged here: the resolver
        refuses what it meets, member by member, and reads what is not loaded.
        Loading ahead stops at the size of one member's largest lineage, so
        damaged records cannot make it read without end.
        """
        level = tuple(token_ids)
        loaded = 0
        while level and loaded <= MAX_LINEAGE_NODES_PER_MEMBER:
            loaded += len(level)
            tokens = self.get_tokens_by_ids(level)
            self._load_rows(token.row_id for token in tokens)
            self._load_parents(level)
            above = dict.fromkeys(parent.parent_token_id for token_id in level for parent in self._parents[token_id])
            level = tuple(token_id for token_id in above if token_id not in self._tokens)

    def _load_rows(self, row_ids: Iterable[str]) -> None:
        missing = tuple(row_id for row_id in dict.fromkeys(row_ids) if row_id not in self._rows)
        if missing:
            self._rows.update(dict.fromkeys(missing))
            self._rows.update({row.row_id: row for row in self._query.get_rows_by_ids(missing)})

    def _load_parents(self, token_ids: Iterable[str]) -> None:
        missing = tuple(token_id for token_id in token_ids if token_id not in self._parents)
        if missing:
            found: dict[str, list[_Parent]] = {token_id: [] for token_id in missing}
            for parent in self._query.get_token_parents_for_tokens(missing):
                if parent.token_id not in found:
                    raise _audit_error(f"a relation child mismatch: token {parent.token_id!r} was not asked for")
                found[parent.token_id].append(parent)
            self._parents.update({token_id: tuple(parents) for token_id, parents in found.items()})

    def get_token(self, token_id: str) -> _Token | None:
        self.get_tokens_by_ids((token_id,))
        return self._tokens[token_id]

    def get_tokens_by_ids(self, token_ids: Sequence[str]) -> list[_Token]:
        missing = tuple(token_id for token_id in token_ids if token_id not in self._tokens)
        if missing:
            fetched = {token.token_id: token for token in self._query.get_tokens_by_ids(missing)}
            if not fetched.keys() <= set(missing):
                raise _audit_error(f"tokens were read that were not asked for: {sorted(fetched.keys() - set(missing))}")
            self._tokens.update(dict.fromkeys(missing))
            self._tokens.update(fetched)
        found = (self._tokens[token_id] for token_id in token_ids)
        return [token for token in found if token is not None]

    def get_token_parents(self, token_id: str) -> list[_Parent]:
        self._load_parents((token_id,))
        return list(self._parents[token_id])

    def get_row(self, row_id: str) -> _Row | None:
        self._load_rows((row_id,))
        return self._rows[row_id]


class _BoundedLineageResolver:
    """Per-member resolver state; never shared across identity candidates."""

    def __init__(self, query: _LineageQueryCache, expected_run: str, expected_row: str) -> None:
        self._query = query
        self._expected_run = expected_run
        self._expected_row = expected_row
        self._memo: dict[str, LineageStructure] = {}
        self._visiting: set[str] = set()
        self._visited: set[str] = set()

    def resolve(self, root: _Token) -> LineageStructure:
        return self._walk(root, 0)

    def _walk(self, token: _Token, depth: int) -> LineageStructure:
        if depth > MAX_LINEAGE_DEPTH:
            raise _audit_error(f"depth exceeds {MAX_LINEAGE_DEPTH}")
        if token.token_id in self._visiting:
            raise _audit_error(f"cycle detected at token {token.token_id!r}")
        if token.token_id in self._memo:
            return self._memo[token.token_id]
        if token.run_id != self._expected_run:
            raise _audit_error(f"cross-run parent {token.token_id!r} belongs to {token.run_id!r}, expected {self._expected_run!r}")
        if token.row_id != self._expected_row:
            raise _audit_error(f"lineage token {token.token_id!r} belongs to row {token.row_id!r}, expected {self._expected_row!r}")
        row = self._query.get_row(token.row_id)
        if row is None or row.row_id != token.row_id or row.run_id != self._expected_run:
            raise _audit_error(f"lineage token {token.token_id!r} has a missing or cross-run row")
        self._visited.add(token.token_id)
        if len(self._visited) > MAX_LINEAGE_NODES_PER_MEMBER:
            raise _audit_error(f"node count exceeds {MAX_LINEAGE_NODES_PER_MEMBER}")
        self._visiting.add(token.token_id)
        parents = list(self._query.get_token_parents(token.token_id))
        if len(parents) > MAX_LINEAGE_PARENTS:
            raise _audit_error(f"fan-in exceeds {MAX_LINEAGE_PARENTS}")
        if not parents and (token.join_group_id is not None or token.lineage_path):
            raise _audit_error(f"token {token.token_id!r} claims lineage metadata without a parent relation")
        ordinals = [parent.ordinal for parent in parents]
        if any(type(ordinal) is not int or ordinal < 0 for ordinal in ordinals):
            raise _audit_error(f"token {token.token_id!r} has a non-canonical parent ordinal")
        # Fork/expand encode the child's durable sibling position on their
        # sole relation, so a singleton ordinal need not be zero.  A
        # multi-parent join is the shape whose parent slots must be dense.
        if len(parents) > 1 and sorted(ordinals) != list(range(len(parents))):
            raise _audit_error(f"token {token.token_id!r} has duplicate or non-dense parent ordinals")
        parent_ids = [parent.parent_token_id for parent in parents]
        if len(parent_ids) != len(set(parent_ids)):
            raise _audit_error(f"token {token.token_id!r} repeats a parent token")
        hydrated = {item.token_id: item for item in self._query.get_tokens_by_ids(tuple(parent_ids))}
        if set(hydrated) != set(parent_ids):
            missing = sorted(set(parent_ids) - set(hydrated))
            raise _audit_error(f"token {token.token_id!r} references missing parents {missing}")
        entries = tuple(
            (relation.ordinal, self._walk(hydrated[relation.parent_token_id], depth + 1))
            for relation in sorted(parents, key=lambda parent: parent.ordinal)
        )
        self._visiting.remove(token.token_id)
        self._memo[token.token_id] = entries
        return entries


def resolve_sink_effect_members(
    source: _LineageSource,
    candidates: Iterable[SinkEffectMemberCandidate],
) -> tuple[SinkEffectMember, ...]:
    """Resolve, validate, bound, and densely order exact sink-boundary rows."""
    query = _LineageQueryCache(source.query)
    candidate_tuple = tuple(candidates)
    if not candidate_tuple:
        raise ValueError("sink effect members must be non-empty")
    if any(type(candidate) is not SinkEffectMemberCandidate for candidate in candidate_tuple):
        raise TypeError("candidates must contain exact SinkEffectMemberCandidate values")
    token_ids = tuple(candidate.token_id for candidate in candidate_tuple)
    if len(set(token_ids)) != len(token_ids):
        raise _audit_error("candidate token IDs must be unique")

    ordered_inputs: list[
        tuple[int, LineageStructure, str, str, str, str, Mapping[str, object], str, str | None, SinkEffectRoutingContext | None]
    ] = []
    for place, candidate in enumerate(candidate_tuple):
        if place % _MEMBER_PAGE == 0:
            query.load(token_ids[place : place + _MEMBER_PAGE])
        root = query.get_token(candidate.token_id)
        if root is None:
            raise _audit_error(f"member token {candidate.token_id!r} is missing")
        expected_run = root.run_id
        structure = _BoundedLineageResolver(query, expected_run, root.row_id).resolve(root)
        row = query.get_row(root.row_id)
        if row is None:
            raise _audit_error(f"member token {root.token_id!r} references missing row {root.row_id!r}")
        if row.run_id != expected_run or row.row_id != root.row_id:
            raise _audit_error(f"member token {root.token_id!r} has a cross-run or divergent row link")
        if type(row.ingest_sequence) is not int or row.ingest_sequence < 0:
            raise _audit_error(f"row {row.row_id!r} has invalid ingest_sequence")
        lineage_json = canonical_json(_structure_as_json_value(structure))
        if len(lineage_json.encode("utf-8")) > MAX_LINEAGE_EVIDENCE_BYTES:
            raise _audit_error(f"lineage evidence exceeds {MAX_LINEAGE_EVIDENCE_BYTES} bytes")
        try:
            payload_hash = stable_hash(candidate.row)
            pending_identity_hash = stable_hash(candidate.pending_identity)
        except (TypeError, ValueError) as exc:
            raise _audit_error(f"member {root.token_id!r} has non-canonical sink-boundary input") from exc
        ordered_inputs.append(
            (
                row.ingest_sequence,
                structure,
                root.token_id,
                root.row_id,
                lineage_json,
                payload_hash,
                candidate.row,
                pending_identity_hash,
                candidate.primary_effect_id,
                candidate.routing_context,
            )
        )

    ordered_inputs.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(
        SinkEffectMember(
            ordinal=ordinal,
            token_id=item[2],
            row_id=item[3],
            ingest_sequence=item[0],
            lineage_json=item[4],
            lineage_hash=sha256(item[4].encode("utf-8")).hexdigest(),
            payload_hash=item[5],
            row=item[6],
            pending_identity_hash=item[7],
            primary_effect_id=item[8],
            routing_context=item[9],
        )
        for ordinal, item in enumerate(ordered_inputs)
    )


def _derived_ids(effect_id: str, member_count: int) -> tuple[str, str, tuple[str, ...]]:
    artifact_id = _labeled_hash("sink-effect-artifact-v1", {"effect_id": effect_id})
    idempotency_key = _labeled_hash("sink-effect-artifact-idempotency-v1", {"effect_id": effect_id})
    member_ids = tuple(
        _labeled_hash("sink-effect-member-v1", {"effect_id": effect_id, "ordinal": ordinal}) for ordinal in range(member_count)
    )
    return artifact_id, idempotency_key, member_ids


def _pipeline_membership(members: Sequence[SinkEffectMember]) -> list[SinkEffectMembershipEntry]:
    return [
        {
            "ingest_sequence": member.ingest_sequence,
            "lineage_hash": member.lineage_hash,
            "ordinal": member.ordinal,
            "payload_hash": member.payload_hash,
            "pending_identity_hash": member.pending_identity_hash,
            "primary_effect_id": member.primary_effect_id,
            "row_id": member.row_id,
            "token_id": member.token_id,
        }
        for member in members
    ]


def compute_pipeline_membership_hash(members: Sequence[SinkEffectMember]) -> str:
    """Bind the original complete member manifest, including pending context."""
    return _labeled_hash("sink-effect-membership-v1", _pipeline_membership(members))


def _checked_pipeline_members(
    *,
    run_id: str,
    sink_node_id: str,
    role: SinkEffectRole,
    members: Sequence[SinkEffectMember],
) -> tuple[SinkEffectMember, ...]:
    """Run the pipeline identity's input checks, in its refusal order."""
    if type(role) is not SinkEffectRole:
        raise TypeError("role must be exact SinkEffectRole")
    if not run_id or not sink_node_id:
        raise ValueError("run_id and sink_node_id must be non-empty")
    member_tuple = tuple(members)
    if not member_tuple or any(type(member) is not SinkEffectMember for member in member_tuple):
        raise ValueError("pipeline identity requires exact non-empty members")
    if [member.ordinal for member in member_tuple] != list(range(len(member_tuple))):
        raise ValueError("pipeline members must be dense and ordered")
    return member_tuple


def _pipeline_effect_hashes(
    *,
    run_id: str,
    sink_node_id: str,
    role: SinkEffectRole,
    config_hash: str,
    requested_target_hash: str,
    members: tuple[SinkEffectMember, ...],
) -> tuple[str, str, str, str]:
    """Return the membership, group-payload, effect and stream hashes, in encoding order."""
    membership = _pipeline_membership(members)
    membership_hash = _labeled_hash("sink-effect-membership-v1", membership)
    group_payload_hash = _labeled_hash("sink-effect-group-payload-v1", [member.payload_hash for member in members])
    effect_id = _labeled_hash(
        "sink-effect-pipeline-v1",
        {
            "config_hash": config_hash,
            "input_kind": SinkEffectInputKind.PIPELINE_MEMBERS.value,
            "limits": _LINEAGE_LIMITS,
            "membership": membership,
            "protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
            "requested_target_hash": requested_target_hash,
            "role": role.value,
            "run_id": run_id,
            "sink_node_id": sink_node_id,
        },
    )
    stream_id = _labeled_hash(
        "sink-effect-stream-v1",
        {
            "requested_target_hash": requested_target_hash,
            "run_id": run_id,
            "sink_node_id": sink_node_id,
        },
    )
    return membership_hash, group_payload_hash, effect_id, stream_id


def _is_plain_utf8_text(value: object) -> bool:
    """An exact ``str`` RFC 8785 can encode: Python text fails UTF-8 only on a lone surrogate."""
    return type(value) is str and (value.isascii() or not any("\ud800" <= char <= "\udfff" for char in value))


def _pipeline_hashes_encodable(*, run_id: str, sink_node_id: str, members: tuple[SinkEffectMember, ...]) -> bool:
    """True when ``_pipeline_effect_hashes`` cannot refuse these checked inputs.

    Its only free values are the run and node ids and each member's ingest
    sequence, row id and token id; every other value it encodes is a validated
    hex digest, a small ordinal or a constant.
    """
    return (
        _is_plain_utf8_text(run_id)
        and _is_plain_utf8_text(sink_node_id)
        and all(
            member.ingest_sequence <= _SAFE_INTEGER_MAX and _is_plain_utf8_text(member.row_id) and _is_plain_utf8_text(member.token_id)
            for member in members
        )
    )


def compute_pipeline_effect_request_hashes(
    *,
    run_id: str,
    sink_node_id: str,
    role: SinkEffectRole,
    sink_config: Mapping[str, object],
    target_config: Mapping[str, object],
    members: Sequence[SinkEffectMember],
) -> tuple[str, str]:
    """Return ``(config_hash, requested_target_hash)`` for a pipeline reservation request.

    Same validation, refusals and hashes as ``compute_pipeline_effect_identity``,
    without the effect, stream, artifact and member identities: the reservation
    request clears member ids and the reservation derives every identity itself
    from the request (``sink_effect_reservation._pipeline_identity``).
    """
    member_tuple = _checked_pipeline_members(run_id=run_id, sink_node_id=sink_node_id, role=role, members=members)
    config_hash = _credential_free_hash("sink-effect-config-v1", sink_config, "sink_config")
    requested_target_hash = compute_sink_effect_target_hash(target_config)
    if not _pipeline_hashes_encodable(run_id=run_id, sink_node_id=sink_node_id, members=member_tuple):
        # An input the identity encodings refuse (an ingest sequence past 2**53-1,
        # a lone surrogate): encode them so the caller gets that same refusal,
        # here, before any member payload is persisted.
        _pipeline_effect_hashes(
            run_id=run_id,
            sink_node_id=sink_node_id,
            role=role,
            config_hash=config_hash,
            requested_target_hash=requested_target_hash,
            members=member_tuple,
        )
    return config_hash, requested_target_hash


def compute_pipeline_effect_identity(
    *,
    run_id: str,
    sink_node_id: str,
    role: SinkEffectRole,
    sink_config: Mapping[str, object],
    target_config: Mapping[str, object],
    members: Sequence[SinkEffectMember],
) -> SinkEffectIdentity:
    """Compute the complete pipeline-member identity without attempt state."""
    member_tuple = _checked_pipeline_members(run_id=run_id, sink_node_id=sink_node_id, role=role, members=members)
    config_hash = _credential_free_hash("sink-effect-config-v1", sink_config, "sink_config")
    requested_target_hash = compute_sink_effect_target_hash(target_config)
    membership_hash, group_payload_hash, effect_id, stream_id = _pipeline_effect_hashes(
        run_id=run_id,
        sink_node_id=sink_node_id,
        role=role,
        config_hash=config_hash,
        requested_target_hash=requested_target_hash,
        members=member_tuple,
    )
    artifact_id, idempotency_key, member_ids = _derived_ids(effect_id, len(member_tuple))
    bound_members = tuple(replace(member, member_effect_id=member_ids[member.ordinal]) for member in member_tuple)
    return SinkEffectIdentity(
        effect_id=effect_id,
        artifact_id=artifact_id,
        artifact_idempotency_key=idempotency_key,
        stream_id=stream_id,
        config_hash=config_hash,
        requested_target_hash=requested_target_hash,
        membership_or_manifest_hash=membership_hash,
        group_payload_hash=group_payload_hash,
        input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        members=bound_members,
        member_ids=member_ids,
    )


compute_effect_identity = compute_pipeline_effect_identity


def compute_audit_export_effect_identity(
    snapshot: SinkEffectAuditExportSnapshotInput,
    target_config: Mapping[str, object],
    *,
    sink_node_id: str,
    role: SinkEffectRole,
) -> SinkEffectIdentity:
    """Compute the zero-member audit-export effect identity."""
    if type(snapshot) is not SinkEffectAuditExportSnapshotInput:
        raise TypeError("snapshot must be exact SinkEffectAuditExportSnapshotInput")
    if type(role) is not SinkEffectRole:
        raise TypeError("role must be exact SinkEffectRole")
    descriptor = snapshot.signed_manifest
    if descriptor.signature_algorithm is not snapshot.signing_mode:
        raise ValueError("signed manifest signature algorithm does not match snapshot signing mode")
    if descriptor.signature_key_id != snapshot.signer_key_id:
        raise ValueError("signed manifest signer does not match snapshot signer")
    expected_chain = (
        "sha256_concat_record_sha256_v1"
        if snapshot.signing_mode is AuditExportSigningMode.UNSIGNED
        else "sha256_concat_hmac_sha256_signatures_v1"
    )
    if descriptor.record_chain_algorithm != expected_chain:
        raise ValueError("signed manifest record-chain algorithm does not match snapshot signing mode")
    target_config_hash = compute_sink_effect_target_hash(target_config)
    manifest_component = final_manifest_identity_payload(descriptor)
    final_manifest_hash = hash_final_manifest_identity_payload(manifest_component)
    effect_payload: dict[str, ClosedAuditExportJSON] = {
        "export_format": snapshot.export_format.value,
        "final_manifest_identity_hash": final_manifest_hash,
        "input_kind": SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT.value,
        "manifest_hash": snapshot.manifest_hash,
        "protocol_version": SINK_EFFECT_PROTOCOL_VERSION,
        "registry_key_hash": snapshot.registry_key_hash,
        "role": role.value,
        "serialization_version": snapshot.serialization_version,
        "signer_key_id": snapshot.signer_key_id,
        "signing_mode": snapshot.signing_mode.value,
        "sink_node_id": sink_node_id,
        "snapshot_hash": snapshot.snapshot_hash,
        "snapshot_id": snapshot.snapshot_id,
        "source_run_id": snapshot.source_run_id,
        "target_config_hash": target_config_hash,
    }
    effect_id = H(C("sink-effect-audit-export-effect-v1", effect_payload))
    stream_id = _labeled_hash(
        "sink-effect-stream-v1",
        {
            "requested_target_hash": target_config_hash,
            "run_id": snapshot.source_run_id,
            "sink_node_id": sink_node_id,
        },
    )
    artifact_id, idempotency_key, member_ids = _derived_ids(effect_id, 0)
    return SinkEffectIdentity(
        effect_id=effect_id,
        artifact_id=artifact_id,
        artifact_idempotency_key=idempotency_key,
        stream_id=stream_id,
        config_hash=target_config_hash,
        requested_target_hash=target_config_hash,
        membership_or_manifest_hash=snapshot.manifest_hash,
        group_payload_hash=snapshot.snapshot_hash,
        input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT,
        members=(),
        member_ids=member_ids,
        snapshot_hash=snapshot.snapshot_hash,
        final_manifest_identity_hash=final_manifest_hash,
    )


__all__ = [
    "MAX_LINEAGE_DEPTH",
    "MAX_LINEAGE_EVIDENCE_BYTES",
    "MAX_LINEAGE_NODES_PER_MEMBER",
    "MAX_LINEAGE_PARENTS",
    "compute_audit_export_effect_identity",
    "compute_effect_identity",
    "compute_pipeline_effect_identity",
    "compute_pipeline_effect_request_hashes",
    "compute_pipeline_membership_hash",
    "compute_sink_effect_target_hash",
    "resolve_sink_effect_members",
]
