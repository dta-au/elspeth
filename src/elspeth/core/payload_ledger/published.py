"""Take this worker's own hold on a payload that its RUN already published.

A receipt lives in one store object. The leader's plugin and evidence reads do
not see a receipt acquired by a claimed item's writer, a follower, or the
process that ran before a resume. The durable publication names the owner, the
field and the exact incarnation, so a later reader can acquire its own hold
before the read.
"""

from __future__ import annotations

from sqlalchemy import Connection, and_, or_, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.schema import payload_associations_table, payload_obligations_table, payload_publications_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.pins import published_members
from elspeth.core.payload_ledger.runtime import RunPayloadStore


def published_incarnation_on(
    conn: Connection,
    store: RunPayloadStore,
    *,
    owner_table: str,
    owner_key: str,
    field_name: str,
    ref: str,
    identities: tuple[tuple[str, str], ...],
) -> int:
    """Find the one live publication of this field by its exact owner.

    ``identities`` are the (publication_id, operation_id) pairs that the
    owner's writers can have used.
    """
    holder = store.authority.holder
    members = published_members(store.binding, holder).subquery()
    p, a, o = payload_publications_table.c, payload_associations_table.c, payload_obligations_table.c
    found = conn.execute(
        select(o.incarnation)
        .join_from(payload_obligations_table, payload_publications_table, o.publication_id == p.publication_id)
        .join(payload_associations_table, and_(a.publication_id == o.publication_id, a.sha256 == o.sha256))
        .join(
            members,
            and_(members.c.attempt_id == o.attempt_id, members.c.sha256 == o.sha256, members.c.incarnation == o.incarnation),
        )
        .where(
            p.namespace == store.binding.namespace,
            p.kind == holder.kind,
            p.holder_id == holder.holder_id,
            p.generation == holder.generation,
            p.owner_table == owner_table,
            p.owner_key == owner_key,
            or_(*(and_(p.publication_id == publication, p.operation_id == operation) for publication, operation in identities)),
            a.field_name == field_name,
            a.sha256 == ref,
            a.retirement_id.is_(None),
            o.retirement_id.is_(None),
        )
        .limit(2)
    ).all()
    if len(found) != 1:
        raise AuditIntegrityError(f"Expected one live {field_name} publication for {owner_table} {owner_key}")
    return int(found[0].incarnation)


def hold_published(
    store: RunPayloadStore,
    *,
    owner_table: str,
    owner_key: str,
    field_name: str,
    ref: str,
    identities: tuple[tuple[str, str], ...],
) -> None:
    """Verify the owner's publication, then hold exactly the incarnation it names."""
    require_no_active_transaction(store.db.engine)
    with store.db.read_only_connection() as conn:
        incarnation = published_incarnation_on(
            conn, store, owner_table=owner_table, owner_key=owner_key, field_name=field_name, ref=ref, identities=identities
        )
    store.require_current(ref, incarnation=incarnation)
