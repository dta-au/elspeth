"""Durable scheduler event store.

Writes one ``scheduler_events`` audit row per state transition on the
caller's connection. Every scheduler component records through ONE shared
``SchedulerEventStore`` instance (composed by the facade), so a test can
intercept the whole event plane at a single seam. Extracted from
``TokenSchedulerRepository`` (archived issue elspeth-ef9c36d767).

Row identity and replay order are the database-assigned ``seq`` (epoch 38);
``event_id`` is a content digest of the transition that excludes
``recorded_at`` and is not unique — two identical transitions of one work
item inside one database second are two rows with one ``event_id``
(elspeth-5d66fc5ed1). Readers order by ``seq``, never by ``recorded_at``
(elspeth-2d436dd6e8).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.hashing import canonical_json_loads, stable_hash
from elspeth.contracts.scheduler import SchedulerEvent, SchedulerEventType, TokenWorkStatus
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.bind_budget import bind_budget_chunks
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import runs_table, scheduler_events_table, token_work_items_table
from elspeth.core.payload_ledger.uses import sites_on

IMAGE_EVENTS = (
    SchedulerEventType.ENQUEUE,
    SchedulerEventType.MARK_BLOCKED,
    SchedulerEventType.MARK_PENDING_SINK,
    SchedulerEventType.RECOVER_EXPIRED_LEASE,
    SchedulerEventType.RESUME_REQUEUE_FAILED,
)


@dataclass(frozen=True, slots=True)
class SchedulerEventRecord:
    """One transition's audit fields, prepared before a batch insert."""

    event_type: SchedulerEventType
    run_id: str
    token_id: str
    work_item_id: str
    node_id: str | None
    from_status: TokenWorkStatus | None
    to_status: TokenWorkStatus
    from_lease_owner: str | None
    to_lease_owner: str | None
    from_attempt: int | None
    to_attempt: int
    recorded_at: datetime
    from_lease_expires_at: datetime | None = None
    to_lease_expires_at: datetime | None = None
    caller_owner: str | None = None
    context: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "context")


class SchedulerEventValues(TypedDict):
    event_type: str
    run_id: str
    token_id: str
    work_item_id: str
    node_id: str | None
    from_status: str | None
    to_status: str
    from_lease_owner: str | None
    to_lease_owner: str | None
    from_attempt: int | None
    to_attempt: int
    recorded_at: datetime
    from_lease_expires_at: datetime | None
    to_lease_expires_at: datetime | None
    caller_owner: str | None
    context_json: str
    event_id: str


def scheduler_event_id(event: SchedulerEventRecord | SchedulerEvent, context_json: str, envelope_hash: str | None) -> str:
    """Use the same transition identity for publication and reinspection."""
    # Content identity only: event.recorded_at is deliberately absent (epoch 38).
    event_identity = canonical_json(
        {
            "caller_owner": event.caller_owner,
            "context_json": context_json,
            "event_type": event.event_type.value,
            "from_attempt": event.from_attempt,
            "from_lease_expires_at": None if event.from_lease_expires_at is None else event.from_lease_expires_at.isoformat(),
            "from_lease_owner": event.from_lease_owner,
            "from_status": None if event.from_status is None else event.from_status.value,
            "node_id": event.node_id,
            "run_id": event.run_id,
            "to_attempt": event.to_attempt,
            "to_lease_expires_at": None if event.to_lease_expires_at is None else event.to_lease_expires_at.isoformat(),
            "to_lease_owner": event.to_lease_owner,
            "to_status": event.to_status.value,
            "token_id": event.token_id,
            "work_item_id": event.work_item_id,
        }
    )
    transition = hashlib.sha256(event_identity.encode()).hexdigest()
    if event.event_type in IMAGE_EVENTS:
        if envelope_hash is None:
            raise AuditIntegrityError("Missing queue image for scheduler transition")
        return stable_hash((transition, envelope_hash))
    return transition


def _image_hashes(conn: Connection, records: Sequence[SchedulerEventRecord]) -> dict[str, str]:
    """Bind the post-transition image on the writer's connection, even with zero files."""
    from elspeth.core.landscape.scheduler.payloads import _Envelope

    ids = sorted({record.work_item_id for record in records if record.event_type in IMAGE_EVENTS})
    hashes: dict[str, str] = {}
    items = token_work_items_table
    for page in bind_budget_chunks(ids):
        images = {}
        groups: dict[tuple[str, str], list[str]] = {}
        query = (
            select(items, runs_table.c.payload_namespace)
            .join(runs_table, runs_table.c.run_id == items.c.run_id)
            .where(items.c.work_item_id.in_(page))
        )
        for row in conn.execute(query).mappings():
            image = _Envelope.from_row(row)
            images[image.prefix] = image
            if row["payload_namespace"] is not None and image.pending_sink_name is None:
                groups.setdefault((image.run_id, row["payload_namespace"]), []).append(image.prefix)
        accepted: dict[str, list[tuple[str, str]]] = {prefix: [] for prefix in images}
        for (run_id, namespace), prefixes in groups.items():
            for use in sites_on(conn, namespace=namespace, run_id=run_id, prefixes=prefixes):
                accepted[use.site[:64]].append((use.site, use.digest))
        for prefix, image in images.items():
            hashes[image.item_id] = image.evidence(accepted[prefix])
    if len(hashes) != len(ids):
        raise AuditIntegrityError("Missing work item for scheduler image event")
    return hashes


def _event_values(event: SchedulerEventRecord, hashes: Mapping[str, str]) -> SchedulerEventValues:
    context_json = canonical_json({} if event.context is None else dict(event.context))
    values: SchedulerEventValues = {
        "event_id": scheduler_event_id(event, context_json, hashes[event.work_item_id] if event.event_type in IMAGE_EVENTS else None),
        "run_id": event.run_id,
        "token_id": event.token_id,
        "work_item_id": event.work_item_id,
        "node_id": event.node_id,
        "event_type": event.event_type.value,
        "from_status": None if event.from_status is None else event.from_status.value,
        "to_status": event.to_status.value,
        "from_lease_owner": event.from_lease_owner,
        "to_lease_owner": event.to_lease_owner,
        "from_lease_expires_at": event.from_lease_expires_at,
        "to_lease_expires_at": event.to_lease_expires_at,
        "from_attempt": event.from_attempt,
        "to_attempt": event.to_attempt,
        "recorded_at": event.recorded_at,
        "caller_owner": event.caller_owner,
        "context_json": context_json,
    }
    return values


class SchedulerEventStore:
    """Append-only writer (and recovery-event reader) for ``scheduler_events``."""

    def record(
        self,
        conn: Connection,
        *,
        event_type: SchedulerEventType,
        run_id: str,
        token_id: str,
        work_item_id: str,
        node_id: str | None,
        from_status: TokenWorkStatus | None,
        to_status: TokenWorkStatus,
        from_lease_owner: str | None,
        to_lease_owner: str | None,
        from_attempt: int | None,
        to_attempt: int,
        recorded_at: datetime,
        from_lease_expires_at: datetime | None = None,
        to_lease_expires_at: datetime | None = None,
        caller_owner: str | None = None,
        context: Mapping[str, object] | None = None,
        image_hash: str | None = None,
    ) -> None:
        record = SchedulerEventRecord(
            event_type=event_type,
            run_id=run_id,
            token_id=token_id,
            work_item_id=work_item_id,
            node_id=node_id,
            from_status=from_status,
            to_status=to_status,
            from_lease_owner=from_lease_owner,
            to_lease_owner=to_lease_owner,
            from_attempt=from_attempt,
            to_attempt=to_attempt,
            recorded_at=recorded_at,
            from_lease_expires_at=from_lease_expires_at,
            to_lease_expires_at=to_lease_expires_at,
            caller_owner=caller_owner,
            context=context,
        )
        try:
            if (image_hash is not None) != (event_type in IMAGE_EVENTS):
                raise AuditIntegrityError("Expected an image hash exactly for image transitions")
            values = _event_values(record, {} if image_hash is None else {work_item_id: image_hash})
            event_id = values["event_id"]
            inserted_seq = conn.execute(
                scheduler_events_table.insert().values(**values).returning(scheduler_events_table.c.seq)
            ).scalar_one()
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"Scheduler event {event_type.value!r} failed for run_id={run_id!r} "
                f"work_item_id={work_item_id!r} — database rejected audit write: {type(exc).__name__}"
            ) from exc
        if type(inserted_seq) is not int or inserted_seq < 1:
            raise LandscapeRecordError(
                f"Scheduler event {event_type.value!r} returned unexpected seq={inserted_seq!r} for "
                f"run_id={run_id!r} work_item_id={work_item_id!r} event_id={event_id!r}; expected a positive integer."
            )

    def record_many(self, conn: Connection, *, records: Sequence[SchedulerEventRecord]) -> None:
        """Append a transition batch in caller order on the caller's transaction."""
        if not records:
            return
        try:
            hashes = _image_hashes(conn, records)
            values = [_event_values(record, hashes) for record in records]
            inserted = (
                conn.execute(
                    scheduler_events_table.insert().returning(scheduler_events_table.c.seq, sort_by_parameter_order=True),
                    values,
                )
                .scalars()
                .all()
            )
        except SQLAlchemyError as exc:
            raise LandscapeRecordError("Scheduler event batch failed; database rejected audit write") from exc
        if len(inserted) != len(records) or any(type(seq) is not int or seq < 1 for seq in inserted):
            raise LandscapeRecordError("Scheduler event batch returned an invalid sequence image")

    @staticmethod
    def recovery_event_for_previous_work_item(
        conn: Connection,
        *,
        run_id: str,
        previous_work_item_id: str,
    ) -> RowMapping | None:
        recovery_events = (
            conn.execute(
                select(scheduler_events_table)
                .where(scheduler_events_table.c.run_id == run_id)
                .where(scheduler_events_table.c.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value)
                .order_by(scheduler_events_table.c.seq.desc())
            )
            .mappings()
            .all()
        )
        for event in recovery_events:
            try:
                context = canonical_json_loads(event["context_json"])
            except json.JSONDecodeError as exc:
                raise AuditIntegrityError(
                    f"Corrupt scheduler recovery event context_json for event_id={event['event_id']!r}: {exc}"
                ) from exc
            if type(context) is not dict:
                raise AuditIntegrityError(
                    f"Corrupt scheduler recovery event context_json for event_id={event['event_id']!r}: "
                    f"expected object, got {type(context).__name__}"
                )
            if "previous_work_item_id" not in context:
                continue
            previous = context["previous_work_item_id"]
            if type(previous) is not str:
                raise AuditIntegrityError(
                    f"Corrupt scheduler recovery event context_json for event_id={event['event_id']!r}: "
                    f"previous_work_item_id must be str, got {type(previous).__name__}"
                )
            if previous == previous_work_item_id:
                return event
        return None
