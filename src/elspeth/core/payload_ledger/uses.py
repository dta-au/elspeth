"""Project payload uses and check one owner's evidence with no store access.

Callers supply the durable owner, the reclassified envelope and the decisions
loaded for one namespace and run. A settled image never acquires a new role.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from typing import TYPE_CHECKING, Literal, NamedTuple

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyFailure, DependencyManifest, DependencyRejection
from elspeth.core.landscape.bind_budget import bind_budget_chunks

if TYPE_CHECKING:
    from elspeth.contracts.audit import Token
    from elspeth.contracts.payload_policy import RunPayloadPolicy
    from elspeth.core.payload_ledger.rejections import RefusedReference


type OwnerKind = Literal["RUN", "GRANT", "IMPORT"]


class PayloadUse(NamedTuple):
    namespace: str
    owner_kind: OwnerKind
    owner_id: str
    purpose: Literal["CONTENT", "SNAPSHOT", "SUPPLIED"]
    site: str
    digest: str


def membership_uses(
    *,
    namespace: str,
    owner_kind: OwnerKind,
    owner_id: str,
    content: Iterable[str],
    snapshot: str | None,
    supplied: Iterable[str],
    web_run: bool,
) -> tuple[PayloadUse, ...]:
    """Project empty-site facts independently. Supply can precede registration.

    Pass only actual byte inputs in supplied, even when installation found
    identical content. The owner ID of a grant identifies the exact issue.
    """
    if not namespace or not owner_id or owner_kind not in ("RUN", "GRANT", "IMPORT"):
        raise AuditIntegrityError("Missing payload use owner")
    uses = {PayloadUse(namespace, owner_kind, owner_id, "CONTENT", "", digest) for digest in content}
    if snapshot is not None:
        if owner_kind != "GRANT":
            raise AuditIntegrityError("Only a grant can own a snapshot")
        uses.add(PayloadUse(namespace, owner_kind, owner_id, "SNAPSHOT", "", snapshot))
    if web_run:
        if owner_kind != "RUN":
            raise AuditIntegrityError("Web supply requires a run")
        uses.update(PayloadUse(namespace, owner_kind, owner_id, "SUPPLIED", "", digest) for digest in supplied)
    if any(not is_lower_sha256_hex(use.digest) for use in uses):
        raise AuditIntegrityError("Invalid payload membership digest")
    return tuple(sorted(uses))


def site_prefix(*, run_id: str, table: str, durable_key: str) -> str:
    """Use the winning child ID or canonical composite key, including the slot ordinal."""
    if not run_id or not table or not durable_key or table == "token_work_items":
        raise AuditIntegrityError("Expected a durable owner key outside the queue")
    return stable_hash((run_id, table, durable_key))


def site_uses(
    *,
    namespace: str,
    run_id: str,
    prefix: str,
    direct: Iterable[tuple[str, str]],
    manifest: DependencyManifest,
) -> tuple[PayloadUse, ...]:
    """One run CONTENT use per direct field or accepted typed occurrence."""
    if not namespace or not run_id or not is_lower_sha256_hex(prefix):
        raise AuditIntegrityError("Invalid payload site owner")
    manifest.require_row_reads()
    roles: dict[str, str] = {}
    for field, digest in direct:
        if not field or not is_lower_sha256_hex(digest):
            raise AuditIntegrityError("Invalid direct payload reference")
        if roles.setdefault(field, digest) != digest:
            raise AuditIntegrityError("Conflicting payload digests for one site")
    for entry in manifest.entries:
        location = entry.location
        if location in roles:
            raise AuditIntegrityError("Direct field overlaps a typed payload location")
        roles[location] = entry.sha256
    return tuple(sorted(PayloadUse(namespace, "RUN", run_id, "CONTENT", prefix + stable_hash(role), ref) for role, ref in roles.items()))


def refusal_key(*, row_id: str, reference: str | DependencyRejection, step: str | None = None) -> str:
    """Decision key within a namespace and run. Later envelopes cannot replace the first evidence."""
    if not row_id:
        raise AuditIntegrityError("Missing row for payload refusal")
    if isinstance(reference, DependencyRejection):
        if (
            step is not None
            or reference.kind not in ROW_READ_KINDS
            or reference.failure in (DependencyFailure.UNREGISTERED_PAYLOAD, DependencyFailure.NOT_YET_VISIBLE)
        ):
            raise AuditIntegrityError("Expected a malformed row input")
        return stable_hash((row_id, reference.node_id, reference.kind.value, reference.field, reference.index, reference.failure.value))
    if not is_lower_sha256_hex(reference) or step == "":
        raise AuditIntegrityError("Invalid digest or step for payload refusal")
    return stable_hash((row_id, reference) if step is None else (row_id, reference, step))


def reader_refusal(
    *,
    row_ids: Sequence[str],
    digest: str,
    step: str | None,
    decisions: Mapping[tuple[str, ...], RefusedReference],
    accepted_before_batch: Set[tuple[str, str, str]],
) -> RefusedReference | None:
    """Resolve reads after mapping source node and index to the original row ID.

    Only validated typed row reads from source rows and data-bearing tokens
    contribute (source row ID, reading node, digest) to accepted_before_batch.
    """
    for row_id in row_ids:
        if step is not None and (row_id, digest, step) in decisions:
            explicit = decisions[row_id, digest, step]
            if explicit.sha256 != digest or step not in explicit.steps:
                raise AuditIntegrityError("Step refusal disagrees with its decision key")
            return explicit
        if (row_id, digest) not in decisions:
            continue
        decision = decisions[row_id, digest]
        if decision.sha256 != digest:
            raise AuditIntegrityError("Row refusal disagrees with its decision key")
        if step is None or step in decision.steps:
            return decision
        if decision.failure is DependencyFailure.NOT_YET_VISIBLE:
            continue
        if decision.batch_output and (row_id, step, digest) in accepted_before_batch:
            continue
        return decision
    return None


def inherited_refusals(
    *,
    row_id: str,
    member_rows: Collection[str],
    manifest: DependencyManifest,
    decisions: Mapping[tuple[str, ...], RefusedReference],
) -> dict[str, DependencyFailure]:
    """Decisions to save under a NEW batch output's row before its first lookup."""
    manifest.require_row_reads()
    inherited: dict[str, DependencyFailure] = {}
    digests = manifest.digests
    produced = {entry.sha256 for entry in manifest.entries if entry.kind not in ROW_READ_KINDS}
    for member in sorted(set(member_rows) - {row_id}):
        for digest in digests:
            if (row_id, digest) in decisions or (member, digest) not in decisions:
                continue
            if digest in produced:
                raise AuditIntegrityError("Cannot refuse a producer's payload as a row input")
            decision = decisions[member, digest]
            if decision.sha256 != digest:
                raise AuditIntegrityError("Member refusal disagrees with its decision key")
            inherited[digest] = decision.failure
    return inherited


def settled_dependencies(
    *,
    namespace: str,
    run_id: str,
    prefix: str,
    direct: Iterable[tuple[str, str]],
    manifest: DependencyManifest,
    row_id: str | None,
    recorded: Collection[PayloadUse],
    decisions: Mapping[tuple[str, ...], RefusedReference],
) -> DependencyManifest:
    """Check all sites for one immutable image and return just its accepted nested reads.

    Check direct sites before hydration. After decoding, repeat them here
    alongside the typed roles to verify the complete prefix in both directions.
    """
    if row_id is None:
        manifest.require_runnable()
    else:
        manifest.require_row_reads()
    remaining = set(recorded)
    required = site_uses(namespace=namespace, run_id=run_id, prefix=prefix, direct=direct, manifest=DependencyManifest())
    if not remaining.issuperset(required):
        raise AuditIntegrityError("Missing or changed direct payload site")
    remaining.difference_update(required)
    accepted = []
    for entry in manifest.entries:
        use = PayloadUse(namespace, "RUN", run_id, "CONTENT", prefix + stable_hash(entry.location), entry.sha256)
        if use in remaining:
            remaining.remove(use)
            accepted.append(entry)
            continue
        if (
            row_id is None
            or entry.kind not in ROW_READ_KINDS
            or reader_refusal(
                row_ids=(row_id,), digest=entry.sha256, step=entry.node_id, decisions=decisions, accepted_before_batch=frozenset()
            )
            is None
        ):
            raise AuditIntegrityError("Payload dependency lacks an accepted site or applicable refusal")
    if remaining:
        raise AuditIntegrityError("Unexpected or changed payload site")
    return DependencyManifest(tuple(accepted))


class CoalesceEffect(NamedTuple):
    """Fields read from the completed effect independently of its result token."""

    run_id: str
    coalesce_node_id: str
    result_token_id: str
    row_id: str
    result_join_group_id: str
    expected_token_data_ref: str
    parent_set_hash: str
    effect_hash: str


def require_coalesce_effect(*, token: Token, node_id: str, ordered_parent_ids: tuple[str, ...], effect: CoalesceEffect | None) -> None:
    """Compare a completed effect with its independently loaded result and ordered membership."""
    if effect is None:
        raise AuditIntegrityError("Missing completed coalesce effect")
    if (
        token.run_id != effect.run_id
        or effect.coalesce_node_id != node_id
        or token.token_id != effect.result_token_id
        or token.row_id != effect.row_id
        or not effect.result_join_group_id
        or token.join_group_id != effect.result_join_group_id
        or token.token_data_ref != effect.expected_token_data_ref
        or not is_lower_sha256_hex(effect.expected_token_data_ref)
        or token.step_in_pipeline is None
        or not ordered_parent_ids
        or len(set(ordered_parent_ids)) != len(ordered_parent_ids)
    ):
        raise AuditIntegrityError("Coalesce effect differs from its result token or parents")
    expected = stable_hash(
        {
            "ordered_parent_ids": ordered_parent_ids,
            "step_in_pipeline": token.step_in_pipeline,
            "token_data_ref": token.token_data_ref,
        }
    )
    if effect.parent_set_hash != stable_hash(tuple(sorted(ordered_parent_ids))) or effect.effect_hash != expected:
        raise AuditIntegrityError("Coalesce effect has divergent identity hashes")


def web_eligible(
    *,
    namespace: str,
    policy: RunPayloadPolicy,
    requested: Collection[str],
    registered: Set[str],
    verified_supply: Set[str],
    positive_hits: set[tuple[str, str, str, str]],
    lookup: Callable[[str, str, str, Sequence[str]], Iterable[tuple[PayloadUse, str, str, str]]],
) -> frozenset[str]:
    """Return readable Web digests before file access, using the current Sessions policy.

    Registration is committed CONTENT in this namespace. Only bytes verified
    by this operation can precede it. Each lookup page returns SUPPLIED uses
    joined to (run ID, initiating user, provider). Cache only attributed hits.
    """
    user, provider = policy.read_user_id, policy.read_auth_provider_type
    if user is None or provider is None or not namespace:
        raise AuditIntegrityError("Web eligibility requires an attributed user and namespace")
    wanted = frozenset(requested)
    if any(not is_lower_sha256_hex(digest) for digest in wanted):
        raise AuditIntegrityError("Invalid Web payload digest")
    eligible = wanted.intersection(verified_supply)
    candidates = wanted.intersection(registered) - eligible
    scope = namespace, user, provider
    pending = sorted(d for d in candidates if d not in policy.read_content_hashes and (*scope, d) not in positive_hits)
    found: set[str] = set()
    for page in bind_budget_chunks(pending):
        keys = frozenset(page)
        for use, run_id, initiated_by_user_id, auth_provider_type in lookup(*scope, page):
            if (
                use.namespace == namespace
                and use.owner_kind == "RUN"
                and use.owner_id == run_id
                and use.purpose == "SUPPLIED"
                and use.site == ""
                and use.digest in keys
                and initiated_by_user_id == user
                and auth_provider_type == provider
            ):
                found.add(use.digest)
    positive_hits.update((*scope, digest) for digest in found)
    return eligible | candidates.difference(pending) | found
