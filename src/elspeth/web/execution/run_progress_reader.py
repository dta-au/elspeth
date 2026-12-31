"""Authorized, bounded run-event reads without execution ownership."""

from typing import cast
from uuid import UUID

from sqlalchemy import Engine, func, select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.execution.errors import InvalidRunEventCursorError, RunSessionIntegrityError
from elspeth.web.sessions.models import identities_table, run_events_table, runs_table, sessions_table
from elspeth.web.sessions.protocol import SESSION_RUN_EVENT_TYPE_VALUES, RunEventRecord, SessionRunEventType
from elspeth.web.sessions.time_normalization import restore_utc

#: Each of them ends the stream of a run.
_LAST_EVENTS = ("completed", "cancelled", "failed")


class RepositoryRunProgressReader:
    """Read committed progress on any replica; never acquire a writer fence.

    Every call uses a fresh snapshot so authorization, sequence validation and
    the bounded page describe one database state. No database handles escape
    the call. Every time has its timezone. No call reads more
    than its page, however many events the run has stored. Only a page with the
    run's last event is compared with the number of all of them: a listener
    that began with the newest ones has not seen whether one is missing.

    ``runs_in_this_process`` says that every run of this store belongs to this
    process, as with SQLite: its events then also arrive without the store.
    """

    def __init__(self, engine: Engine, *, runs_in_this_process: bool = False) -> None:
        self.__engine = engine
        self.runs_in_this_process = runs_in_this_process

    def read_newest(self, *, identity_id: str, run_id: UUID, after_sequence: int) -> tuple[RunEventRecord, ...] | None:
        """Read what a new listener needs to show the present state, oldest first.

        These are the newest two events: one that ends a run in failure carries
        no counts, so the counts before it are sent too.
        """
        return self.read_after(identity_id=identity_id, run_id=run_id, after_sequence=after_sequence, limit=2, newest=True)

    def read_after(
        self, *, identity_id: str, run_id: UUID, after_sequence: int, limit: int = 256, newest: bool = False
    ) -> tuple[RunEventRecord, ...] | None:
        if type(after_sequence) is not int or after_sequence < 0:
            raise InvalidRunEventCursorError("after_sequence must be a non-negative exact integer")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise ValueError("limit must be between 1 and 256")
        reads = self.__engine.connect()
        if reads.dialect.name != "sqlite":
            # A read transaction of SQLite has one snapshot as it is.
            reads.execution_options(isolation_level="REPEATABLE READ")
        with reads as conn, conn.begin():
            owner = conn.execute(
                select(
                    runs_table.c.session_id,
                    sessions_table.c.id.label("existing_session_id"),
                    sessions_table.c.user_id,
                    sessions_table.c.auth_provider_type,
                    sessions_table.c.archived_at,
                )
                .select_from(runs_table.outerjoin(sessions_table, runs_table.c.session_id == sessions_table.c.id))
                .where(runs_table.c.id == str(run_id))
            ).one_or_none()
            if owner is None:
                return None
            if owner.existing_session_id is None:
                raise RunSessionIntegrityError(run_id=str(run_id), session_id=owner.session_id)
            identity = conn.execute(
                select(identities_table.c.provider, identities_table.c.access_state).where(identities_table.c.identity_id == identity_id)
            ).one_or_none()
            if (
                identity is None
                or identity.access_state != "active"
                or owner.user_id != identity_id
                or owner.auth_provider_type != identity.provider
                or owner.archived_at is not None
            ):
                return None
            last = conn.execute(select(func.max(run_events_table.c.sequence)).where(run_events_table.c.run_id == str(run_id))).scalar_one()
            if after_sequence > (last or 0):
                raise InvalidRunEventCursorError("after_sequence exceeds committed run history")
            rows = conn.execute(
                select(run_events_table)
                .where(run_events_table.c.run_id == str(run_id), run_events_table.c.sequence > after_sequence)
                .order_by(run_events_table.c.sequence.desc() if newest else run_events_table.c.sequence)
                .limit(limit)
            ).all()
            if newest:
                rows = rows[::-1]
                expected = max(after_sequence, (last or 0) - limit)
            else:
                expected = after_sequence
            for row in rows:
                expected += 1
                if row.sequence != expected:
                    raise AuditIntegrityError("Tier 1: run_events.sequence is noncontiguous")
                if row.event_type not in SESSION_RUN_EVENT_TYPE_VALUES or type(row.data) is not dict:
                    raise AuditIntegrityError("Tier 1: persisted run event has an unknown type or no JSON object")
            if rows and rows[-1].event_type in _LAST_EVENTS:
                stored = conn.execute(
                    select(func.count()).select_from(run_events_table).where(run_events_table.c.run_id == str(run_id))
                ).scalar_one()
                if stored != last:
                    raise AuditIntegrityError("Tier 1: run_events.sequence is noncontiguous")
            try:
                return tuple(
                    RunEventRecord(
                        id=UUID(row.id),
                        run_id=UUID(row.run_id),
                        sequence=row.sequence,
                        timestamp=restore_utc(row.timestamp),
                        event_type=cast(SessionRunEventType, row.event_type),
                        data=row.data,
                    )
                    for row in rows
                )
            except ValueError as exc:
                raise AuditIntegrityError("Tier 1: persisted run event identifiers are invalid") from exc
