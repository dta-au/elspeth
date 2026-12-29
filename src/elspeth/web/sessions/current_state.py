"""The published checkpoint and the composing fence's private working copy."""

from sqlalchemy import ColumnElement, Connection, func, select, update

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.sessions.models import composer_async_operations_table as jobs
from elspeth.web.sessions.models import composition_states_table as states
from elspeth.web.sessions.models import sessions_table as sessions

# A saved reply publishes even with findings. A user Stop (request_cancelled)
# leaves the mark. The same rule governs publication and the history badge.
PUBLISHING_ENDS = frozenset({"completed"})


def current_state_id(session_id: str | ColumnElement[str], context: SessionOperationContext | None = None) -> ColumnElement[str]:
    """Select the published id, or this writer's latest checkpoint under its held fence."""
    marked = select(sessions.c.current_state_id).where(sessions.c.id == session_id).correlate(None).scalar_subquery()
    if context is None or context.operation_kind is not SessionOperationKind.COMPOSE:
        return marked
    own = (
        select(states.c.id)
        .where(states.c.session_id == session_id, states.c.creator_operation_id == context.fence.operation_id)
        .order_by(states.c.version.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    return func.coalesce(own, marked)


def unfinished_state() -> ColumnElement[bool]:
    """History includes the checkpoints of running and failed operations."""
    return (
        select(jobs.c.operation_id)
        .where(
            jobs.c.session_id == states.c.session_id,
            jobs.c.session_operation_id == states.c.creator_operation_id,
            func.coalesce(jobs.c.failure_code, jobs.c.status).not_in(PUBLISHING_ENDS),
        )
        .exists()
    )


def in_composer_turn(conn: Connection, context: SessionOperationContext | None) -> bool:
    """Imports and reverts also hold COMPOSE leases, without a durable turn."""
    if context is None or context.operation_kind is not SessionOperationKind.COMPOSE:
        return False
    fence = context.fence
    job = conn.execute(
        select(jobs.c.session_operation_id, jobs.c.session_operation_lease_token, jobs.c.status).where(
            jobs.c.session_id == fence.session_id, jobs.c.session_operation_epoch == fence.operation_epoch
        )
    ).one_or_none()
    if job is None:
        return False
    if job.session_operation_id != fence.operation_id or job.session_operation_lease_token != fence.lease_token or job.status != "running":
        raise AuditIntegrityError("Composition write does not belong to the active turn")
    return True


def publish_state(conn: Connection, session_id: str, state_id: str | None) -> None:
    """Called under the session write lock together with review supersession."""
    if conn.execute(update(sessions).where(sessions.c.id == session_id).values(current_state_id=state_id)).rowcount != 1:
        raise AuditIntegrityError("Composition publication requires its owning session")
