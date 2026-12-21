"""A run member can acquire at its own scope, never through the leader's seat."""

from dataclasses import replace

from sqlalchemy import select

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.payload_identity import HolderKey, PayloadAuthority, PayloadAuthorityError, PayloadBinding, PayloadHolderKind
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_member_transaction
from elspeth.core.landscape.schema import payload_holders_table, run_coordination_table, runs_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.authority import require_authority_on
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadStore, _ledger, _policy, _verify_root


def member_payload_store(
    db: LandscapeDB,
    *,
    binding: PayloadBinding,
    member_token: WorkerMembershipToken,
    dependencies: PayloadDependencyPlan | None = None,
    policy: RunPayloadPolicy | None = None,
) -> RunPayloadStore:
    """Attach to an existing registration. The observed epoch limits attempts and conveys no seat rights."""
    effective = _policy(db, policy)
    if type(member_token) is not WorkerMembershipToken:
        raise PayloadAuthorityError("Expected an admitted membership token")
    _verify_root(binding)
    h, r, seat = payload_holders_table.c, runs_table.c, run_coordination_table.c
    with fenced_member_transaction(db.engine, member_token=member_token, verb="payload_member") as conn:
        identity = conn.execute(
            select(h.generation, h.reservation_id, seat.leader_epoch)
            .join(runs_table, (r.run_id == h.holder_id) & (r.payload_holder_kind == h.kind) & (r.payload_generation == h.generation))
            .join(run_coordination_table, seat.run_id == r.run_id)
            .where(h.kind == PayloadHolderKind.RUN, h.holder_id == member_token.run_id, h.namespace == binding.namespace)
        ).one_or_none()
        if identity is None:
            raise PayloadAuthorityError("No registered payload generation for this member")
        authority = PayloadAuthority(
            HolderKey(PayloadHolderKind.RUN, member_token.run_id, identity.generation),
            member_token.worker_id,
            identity.leader_epoch,
            reservation_id=identity.reservation_id,
            member_token=member_token,
        )
        require_authority_on(conn, binding, authority)
    return RunPayloadStore(_ledger(db, binding, authority, effective), effective, dependencies=dependencies)


def for_member(store: RunPayloadStore, *, member_token: WorkerMembershipToken) -> RunPayloadStore:
    """Project the same worker to a membership fence, without carrying a leader's cached attempts."""
    if not isinstance(store, RunPayloadStore) or type(member_token) is not WorkerMembershipToken:
        raise PayloadAuthorityError("Expected a RUN store and exact member")
    require_no_active_transaction(store.db.engine)
    authority = store.authority
    if store._ledger.prepared_permit is not None or store._ledger.open_operation_id is not None or authority.item is not None:
        raise PayloadAuthorityError("A scoped payload writer cannot confer membership")
    if authority.member_token == member_token:
        return store
    if authority.token is None or authority.token.membership != member_token:
        raise PayloadAuthorityError("Payload writer belongs to a different worker")
    member = replace(authority, token=None, member_token=member_token)
    return RunPayloadStore(replace(store._ledger, authority=member), store._policy, dependencies=store.dependencies)


def for_claim(store: RunPayloadStore, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> RunPayloadStore:
    """Narrow a worker to an exact item. Each actual use locks and rechecks the same claim."""
    if type(work_item) is not TokenWorkItem:
        raise PayloadAuthorityError("Expected an exact claimed work item")
    member = for_member(store, member_token=member_token)
    authority = replace(member.authority, item=work_item)
    return RunPayloadStore(replace(member._ledger, authority=authority), member._policy, dependencies=member.dependencies)
