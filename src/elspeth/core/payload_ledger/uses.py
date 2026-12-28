"""Project, persist and verify payload uses on the owner's connection.

Callers supply the durable owner, the reclassified envelope and the decisions
loaded for one namespace and run. A settled image never acquires a new role.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from typing import TYPE_CHECKING, Literal, NamedTuple

from sqlalchemy import Connection, String, column, select, union_all, values
from sqlalchemy.dialects.postgresql import insert as postgresql_insert

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.payload_dependencies import ROW_READ_KINDS, DependencyFailure, DependencyManifest, DependencyRejection
from elspeth.core.index_use import rows_in
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import run_attributions_table as attributions

if TYPE_CHECKING:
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


def recorded_on(conn: Connection, wanted: Collection[PayloadUse]) -> set[PayloadUse]:
    return {
        PayloadUse(*row)
        for page in bind_budget_chunks(sorted(wanted), binds_per_item=len(PayloadUse._fields))
        for row in conn.execute(select(uses).where(rows_in(tuple(uses.c), page)))
    }


def write_uses_on(conn: Connection, facts: Iterable[PayloadUse], *, new_run: bool = False) -> None:
    """Write under the caller's fence. Only exact duplicates may be skipped."""
    options = conn.get_execution_options()
    if not conn.in_transaction() or conn.invalidated or WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True:
        raise AuditIntegrityError("Payload uses require the owner's write transaction")
    wanted = set(facts)
    if not wanted:
        return
    if new_run:
        # A fresh header has no prior uses. Check the actual inserted rows
        # before inheritance can supply any of the same digests.
        written = {
            PayloadUse(*row)
            for page in bind_budget_chunks(sorted(wanted), binds_per_item=len(PayloadUse._fields))
            for row in conn.execute(uses.insert().returning(uses), [fact._asdict() for fact in page])
        }
        if written != wanted:
            raise AuditIntegrityError("RUN admission did not record its exact input evidence")
    elif conn.dialect.name == "postgresql":
        stmt = postgresql_insert(uses).on_conflict_do_nothing(index_elements=list(uses.primary_key.columns))
        conn.execute(stmt, [fact._asdict() for fact in sorted(wanted)])
    else:
        # BEGIN IMMEDIATE serializes this difference. The SQLite insert
        # guard also refuses REPLACE on a conflicting owner/site.
        missing = wanted - recorded_on(conn, wanted)
        if missing:
            conn.execute(uses.insert(), [fact._asdict() for fact in sorted(missing)])


def sites_on(conn: Connection, *, namespace: str, run_id: str, prefixes: Collection[str]) -> set[PayloadUse]:
    if any(not is_lower_sha256_hex(prefix) for prefix in prefixes):
        raise AuditIntegrityError("Invalid payload site prefix")
    u = uses.c
    base = select(uses).where(u.namespace == namespace, u.owner_kind == "RUN", u.owner_id == run_id, u.purpose == "CONTENT")
    return {
        PayloadUse(*row)
        # Each site ends in exactly 64 lowercase hex digits. Separate ranges
        # keep both engines on the primary key even for a large prefix page.
        for page in bind_budget_chunks(sorted(set(prefixes)), binds_per_item=6)
        for row in conn.execute(union_all(*(base.where(u.site.between(p + "0" * 64, p + "f" * 64)) for p in page)))
    }


def registered_on(conn: Connection, namespace: str, requested: Collection[str], *, run_id: str | None = None) -> frozenset[str]:
    u = uses.c
    query = select(u.digest).where(u.namespace == namespace, u.owner_kind == "RUN", u.purpose == "CONTENT")
    if run_id is not None:
        query = query.where(u.owner_id == run_id)
    # A single digest may have a site on every row. Stop at the first match.
    found: set[str] = set()
    for page in bind_budget_chunks(sorted(set(requested))):
        wanted = values(column("digest", String)).data([(d,) for d in page]).cte("wanted")
        found.update(conn.scalars(select(wanted.c.digest).where(query.where(u.digest == wanted.c.digest).exists())))
    return frozenset(found)


def membership_uses(
    *,
    namespace: str,
    owner_kind: OwnerKind,
    owner_id: str,
    content: Iterable[str],
    snapshot: str | None = None,
    supplied: Iterable[str] = (),
    web_run: bool = False,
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
            return decisions[row_id, digest, step]
        if (row_id, digest) not in decisions:
            continue
        decision = decisions[row_id, digest]
        if step is None or step in decision.steps:
            return decision
        if decision.failure is DependencyFailure.NOT_YET_VISIBLE:
            continue
        if decision.batch_output and (row_id, step, digest) in accepted_before_batch:
            continue
        return decision
    return None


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


def require_coalesce_hashes(member_ids: tuple[str, ...], step: int, digest: str, parent_set_hash: str, effect_hash: str) -> None:
    """Check the ordered effect and its independent unordered parent identity."""
    if not member_ids or len(set(member_ids)) != len(member_ids) or type(step) is not int or not is_lower_sha256_hex(digest):
        raise AuditIntegrityError("Incomplete coalesce parent membership or token identity")
    expected = stable_hash({"ordered_parent_ids": member_ids, "step_in_pipeline": step, "token_data_ref": digest})
    if parent_set_hash != stable_hash(tuple(sorted(member_ids))) or effect_hash != expected:
        raise AuditIntegrityError("Coalesce effect has divergent identity hashes")


def web_eligible(
    conn: Connection,
    namespace: str,
    policy: RunPayloadPolicy,
    registered: Set[str],
    positive_hits: set[tuple[str, str, str, str]],
) -> frozenset[str]:
    """Filter committed CONTENT by current Sessions visibility or independently attributed byte supply."""
    user, provider = policy.read_user_id, policy.read_auth_provider_type
    if user is None or provider is None or not namespace:
        raise AuditIntegrityError("Web eligibility requires an attributed user and namespace")
    scope = namespace, user, provider
    pending = sorted(d for d in registered if d not in policy.read_content_hashes and (*scope, d) not in positive_hits)
    u, a = uses.c, attributions.c
    query = (
        select(u.digest)
        .distinct()
        .join(attributions, a.run_id == u.owner_id)
        .where(
            u.namespace == namespace,
            u.owner_kind == "RUN",
            u.purpose == "SUPPLIED",
            u.site == "",
            a.initiated_by_user_id == user,
            a.auth_provider_type == provider,
        )
    )
    if policy.continuation_run_id is not None:
        accepted = registered_on(conn, namespace, pending, run_id=policy.continuation_run_id)
        pending = [d for d in pending if d not in accepted]
    found = {d for page in bind_budget_chunks(pending) for d in conn.scalars(query.where(u.digest.in_(page)))}
    positive_hits.update((*scope, digest) for digest in found)
    return frozenset(registered).difference(pending) | found
