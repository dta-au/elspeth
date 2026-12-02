"""Database-backed, single-use run WebSocket credentials shared by replicas."""

from __future__ import annotations

import secrets
from datetime import timedelta
from hashlib import sha256
from typing import final
from uuid import UUID

from sqlalchemy import Engine, delete, insert, select, update

from elspeth.web.auth.models import AuthenticationError, UserIdentity
from elspeth.web.auth.session_token import SessionBinding
from elspeth.web.coordination.database_clock import database_now_value
from elspeth.web.coordination.membership_authority import _DATABASE_CLOCK_SQL, _ensure_utc
from elspeth.web.execution.websocket_ticket import WebSocketCredential, WebSocketTicket
from elspeth.web.sessions.models import identities_table, identity_roles_table, runs_table, sessions_table, websocket_tickets_table

_EXPIRY_CLEANUP_BATCH_SIZE = 100


@final
class RepositorySessionWebsocketTicketAuthority:
    """Handle-free ticket authority; every call owns its complete transaction.

    ``websocket_tickets.user_id`` binds the canonical identity id, never the
    provider subject. Lock order is session, identity, ticket, matching
    session-fenced writers and their identity foreign-key checks. The first ticket
    read only locates these locks; consumption re-reads under the ticket lock
    and uses an atomic conditional update. Wrong-run attempts burn the ticket,
    matching the local store. Database failures propagate to the caller.
    """

    __slots__ = ("_clock_sql", "_engine", "_ttl")

    def __init__(self, engine: Engine, ttl_seconds: int = 30) -> None:
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
            raise ValueError("ttl_seconds must be an integer from 1 through 3600")
        if engine.dialect.name not in _DATABASE_CLOCK_SQL:
            raise NotImplementedError(f"WebSocket ticket authority not implemented for {engine.dialect.name}")
        self._engine = engine
        self._clock_sql = _DATABASE_CLOCK_SQL[engine.dialect.name]
        self._ttl = timedelta(seconds=ttl_seconds)

    def issue(self, *, run_id: str | UUID, user: UserIdentity, binding: SessionBinding) -> WebSocketTicket:
        """Issue only after proving current active identity and session ownership."""
        with self._engine.begin() as conn:
            session = conn.execute(
                select(sessions_table)
                .join(runs_table, runs_table.c.session_id == sessions_table.c.id)
                .where(runs_table.c.id == str(run_id))
                .with_for_update(of=sessions_table)
            ).one_or_none()
            identity = conn.execute(
                select(identities_table).where(identities_table.c.identity_id == user.user_id).with_for_update()
            ).one_or_none()
            user_roles = conn.execute(
                select(identity_roles_table.c.scope, identity_roles_table.c.expires_at, identity_roles_table.c.revoked_at)
                .where(
                    identity_roles_table.c.identity_id == user.user_id,
                    identity_roles_table.c.role == "user",
                )
                .with_for_update()
            ).all()
            now = database_now_value(conn.exec_driver_sql(self._clock_sql).scalar_one())
            holds_user_role = any(
                row.scope is None and row.revoked_at is None and (row.expires_at is None or _ensure_utc(row.expires_at) > now)
                for row in user_roles
            )
            if (
                identity is None
                or identity.kind != "human"
                or identity.access_state != "active"
                or not holds_user_role
                or session is None
                or session.archived_at is not None
                or session.user_id != user.user_id
                or session.auth_provider_type != identity.provider
            ):
                raise AuthenticationError("Run WebSocket access refused")
            # Credentials are transient even when run history is retained. Bound
            # each issuance's cleanup and skip tickets held by another transaction;
            # no identity/session lock is acquired after these ticket locks.
            expired_digests = (
                conn.execute(
                    select(websocket_tickets_table.c.ticket_digest)
                    .where(websocket_tickets_table.c.expires_at <= now)
                    .order_by(websocket_tickets_table.c.expires_at, websocket_tickets_table.c.ticket_digest)
                    .limit(_EXPIRY_CLEANUP_BATCH_SIZE)
                    .with_for_update(skip_locked=True)
                )
                .scalars()
                .all()
            )
            if expired_digests:
                conn.execute(delete(websocket_tickets_table).where(websocket_tickets_table.c.ticket_digest.in_(expired_digests)))
            raw_ticket = secrets.token_urlsafe(32)
            expires_at = now + self._ttl
            conn.execute(
                insert(websocket_tickets_table).values(
                    ticket_digest=sha256(raw_ticket.encode()).hexdigest(),
                    run_id=str(run_id),
                    user_id=identity.identity_id,
                    auth_provider_type=identity.provider,
                    session_family_id=binding.family_id,
                    credential_generation=binding.credential_generation,
                    token_expires_at=binding.expires_at,
                    issued_at=now,
                    expires_at=expires_at,
                )
            )
            return WebSocketTicket(raw_ticket, str(run_id), UserIdentity(identity.identity_id, identity.username), expires_at, binding)

    def consume(self, *, ticket: str, run_id: str | UUID) -> WebSocketCredential | None:
        """Atomically burn one credential, returning only a currently authorized user."""
        if not ticket.strip():
            return None
        digest = sha256(ticket.encode()).hexdigest()
        with self._engine.begin() as conn:
            candidate = conn.execute(select(websocket_tickets_table).where(websocket_tickets_table.c.ticket_digest == digest)).one_or_none()
            if candidate is None:
                return None
            session = conn.execute(
                select(sessions_table)
                .join(runs_table, runs_table.c.session_id == sessions_table.c.id)
                .where(runs_table.c.id == candidate.run_id)
                .with_for_update(of=sessions_table)
            ).one_or_none()
            identity = conn.execute(
                select(identities_table).where(identities_table.c.identity_id == candidate.user_id).with_for_update()
            ).one_or_none()
            user_roles = conn.execute(
                select(identity_roles_table.c.scope, identity_roles_table.c.expires_at, identity_roles_table.c.revoked_at)
                .where(
                    identity_roles_table.c.identity_id == candidate.user_id,
                    identity_roles_table.c.role == "user",
                )
                .with_for_update()
            ).all()
            record = conn.execute(
                select(websocket_tickets_table).where(websocket_tickets_table.c.ticket_digest == digest).with_for_update()
            ).one_or_none()
            now = database_now_value(conn.exec_driver_sql(self._clock_sql).scalar_one())
            holds_user_role = any(
                row.scope is None and row.revoked_at is None and (row.expires_at is None or _ensure_utc(row.expires_at) > now)
                for row in user_roles
            )
            if record is None or record.consumed_at is not None:
                return None
            consumed = conn.execute(
                update(websocket_tickets_table)
                .where(websocket_tickets_table.c.ticket_digest == digest, websocket_tickets_table.c.consumed_at.is_(None))
                .values(consumed_at=now)
                .returning(websocket_tickets_table.c.ticket_digest)
            ).one_or_none()
            if (
                consumed is None
                or record.run_id != str(run_id)
                or _ensure_utc(record.expires_at) <= now
                or identity is None
                or identity.identity_id != record.user_id
                or identity.kind != "human"
                or identity.access_state != "active"
                or not holds_user_role
                or identity.provider != record.auth_provider_type
                or session is None
                or session.user_id != record.user_id
                or session.auth_provider_type != identity.provider
                or session.archived_at is not None
            ):
                return None
            return WebSocketCredential(
                UserIdentity(identity.identity_id, identity.username),
                SessionBinding(record.session_family_id, record.credential_generation, record.token_expires_at),
            )
