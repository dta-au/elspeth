"""A run member can acquire at its own scope, never through the leader's seat."""

from dataclasses import replace

from sqlalchemy import select

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.payload_identity import PayloadAuthority, PayloadAuthorityError, PayloadBinding
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_member_transaction
from elspeth.core.landscape.schema import run_coordination_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.admission import load_admission_on
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.inheritance import inherit_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore, _policy, _Receipts, _verify_root
from elspeth.core.payload_ledger.store import LedgerStore


def member_payload_store(
    db: LandscapeDB,
    *,
    binding: PayloadBinding,
    member_token: WorkerMembershipToken,
    dependencies: PayloadDependencyPlan | None = None,
    policy: RunPayloadPolicy | None = None,
) -> RunPayloadStore:
    """Attach to an existing registration. The observed epoch fences access and conveys no seat rights."""
    effective = _policy(db, policy)
    if type(member_token) is not WorkerMembershipToken:
        raise PayloadAuthorityError("Expected an admitted membership token")
    _verify_root(binding)
    seat = run_coordination_table.c
    with fenced_member_transaction(db.engine, member_token=member_token, verb="payload_member") as conn:
        epoch = conn.execute(select(seat.leader_epoch).where(seat.run_id == member_token.run_id)).scalar_one()
        authority = PayloadAuthority(member_token.run_id, member_token.worker_id, epoch, member_token=member_token)
        ledger = LedgerStore(db, binding, authority, effective)
        ledger._authorize(conn)
        admission = load_admission_on(conn, binding, member_token.run_id)
        if admission.source_run_id is not None:
            inherit_on(conn, binding, member_token.run_id, admission.source_run_id, existing=True)
    return RunPayloadStore(ledger, admission.source_run_id, dependencies=dependencies)


def for_member(store: RunPayloadStore, *, member_token: WorkerMembershipToken) -> RunPayloadStore:
    """Use the same worker's membership fence without the leader's seat rights."""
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
    return RunPayloadStore(
        replace(store._ledger, authority=member),
        store.source_run_id,
        dependencies=store.dependencies,
        _receipts=_Receipts(accepted_before_batch=store._receipts.accepted_before_batch),
    )


def for_claim(store: RunPayloadStore, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> RunPayloadStore:
    """Narrow a worker to an exact item. Each actual use locks and rechecks the same claim."""
    if type(work_item) is not TokenWorkItem:
        raise PayloadAuthorityError("Expected an exact claimed work item")
    member = for_member(store, member_token=member_token)
    authority = replace(member.authority, item=work_item)
    return RunPayloadStore(
        replace(member._ledger, authority=authority),
        member.source_run_id,
        dependencies=member.dependencies,
        _receipts=_Receipts(accepted_before_batch=member._receipts.accepted_before_batch),
    )
