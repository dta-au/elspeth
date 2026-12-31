"""Single typed SQL authority for durable composer operations.

Admission is immutable; a running job is never returned to the queue. Poll
reads omit request bodies and every cross-session discovery has a hard limit.
"""

from __future__ import annotations

import math
import secrets
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Literal, NotRequired, TypedDict, cast, final
from uuid import UUID

import structlog
from pydantic import JsonValue, ValidationError
from sqlalchemy import (
    ColumnElement,
    Connection,
    Engine,
    LargeBinary,
    Row,
    Select,
    Text,
    and_,
    case,
    func,
    insert,
    literal,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationKind
from elspeth.web.coordination.database_clock import database_now, database_now_column, database_now_value
from elspeth.web.coordination.rate_limit_authority import ComposerQuotaAdmission
from elspeth.web.sessions.composer_operations import (
    COMPOSER_OPERATION_PUBLIC_FAILURE_TYPES,
    COMPOSER_OPERATION_REQUEST_JSON_MAX_LENGTH,
    COMPOSER_OPERATION_RESULT_SCHEMA_ERROR,
    COMPOSER_OPERATION_RESULT_SCHEMA_SUCCESS,
    ComposerOperationActiveError,
    ComposerOperationCancelledBeforeStart,
    ComposerOperationCancelledDuringTurn,
    ComposerOperationCancelledFailure,
    ComposerOperationCapacityError,
    ComposerOperationClaim,
    ComposerOperationConflictError,
    ComposerOperationDamagedError,
    ComposerOperationError,
    ComposerOperationFailureCursor,
    ComposerOperationFailureOutcome,
    ComposerOperationFenceLost,
    ComposerOperationKind,
    ComposerOperationPreconditionRefused,
    ComposerOperationPublicFailureType,
    ComposerOperationRecord,
    ComposerOperationRunning,
    ComposerOperationSavedRevisions,
    ComposerOperationSettledBy,
    ComposerTurnDeadlineExpired,
    composer_operation_request_hash,
    composer_operation_result_hash,
    require_canonical_operation_id,
)
from elspeth.web.sessions.current_state import PUBLISHING_ENDS
from elspeth.web.sessions.dead_site_supersession import supersede_dead_site_pending_interpretation_events
from elspeth.web.sessions.locking import locked_session_transaction
from elspeth.web.sessions.models import (
    chat_messages_table,
    composition_states_table,
    sessions_table,
)
from elspeth.web.sessions.models import (
    composer_async_operations_table as jobs,
)
from elspeth.web.sessions.models import (
    session_operation_fences_table as fences,
)
from elspeth.web.sessions.pipeline_settlement_payloads import ComposerOperationBinding
from elspeth.web.sessions.schemas import MessageWithStateResponse, RecomposeRequest, SendMessageRequest
from elspeth.web.sessions.time_normalization import restore_utc

slog = structlog.get_logger()

# Scans and the admission count read stored rows in pages of this size.
_STORED_ROW_PAGE_SIZE = 64
# A scan leaves out this many rows it knows to be damaged, so that it does not
# read them every second. Each one is read again after the interval, in case it
# was repaired. Any other damaged row is read and passed over, so the answer
# never depends on what one process remembers.
_DAMAGED_ROWS_SKIPPED = 256
_DAMAGED_ROW_RECHECK_SECONDS = 60.0
# Damaged rows a process remembers having reported; the oldest is forgotten first.
_DAMAGED_ROWS_REPORTED = 10_000


def _bounded(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 10_000:
        raise ValueError("limit must be between 1 and 10000")


def _identity(session_id: UUID, operation_id: str) -> None:
    if type(session_id) is not UUID or type(operation_id) is not str or str(UUID(operation_id)) != operation_id:
        raise ValueError("session and operation identities must be canonical UUIDs")


def _stored_session_id(row: Row[Any]) -> UUID:
    """Read a scanned row's identity; a spelling no writer stores raises ValueError."""
    if type(row.session_id) is not str or type(row.operation_id) is not str:
        raise ValueError("stored operation identity must be text")
    session_id = UUID(row.session_id)
    if str(session_id) != row.session_id:
        raise ValueError("stored session identity must be a canonical UUID")
    require_canonical_operation_id(row.operation_id)
    return session_id


# Poll reads and scans leave the request body out.
_SCANNED_COLUMNS = tuple(column for column in jobs.c if column.name != "request_json")


def _key(session_id: UUID, operation_id: str) -> tuple[Any, ...]:
    return jobs.c.session_id == str(session_id), jobs.c.operation_id == operation_id


def _record_from_row(row: Row[Any], *, request_json: str | None = None) -> ComposerOperationRecord:
    try:
        record = ComposerOperationRecord(
            session_id=UUID(row.session_id),
            operation_id=row.operation_id,
            kind=row.kind,
            status=row.status,
            request_hash=row.request_hash,
            actor_user_id=row.actor_user_id,
            request_id=row.request_id,
            base_state_id=UUID(row.base_state_id) if row.base_state_id is not None else None,
            deadline_at=restore_utc(row.deadline_at),
            created_at=restore_utc(row.created_at),
            updated_at=restore_utc(row.updated_at),
            started_at=restore_utc(row.started_at) if row.started_at is not None else None,
            settled_at=restore_utc(row.settled_at) if row.settled_at is not None else None,
            cancel_requested_at=restore_utc(row.cancel_requested_at) if row.cancel_requested_at is not None else None,
            claim_token_present=row.claim_token is not None,
            claim_owner_instance_id=row.claim_owner_instance_id,
            claim_expires_at=restore_utc(row.claim_expires_at) if row.claim_expires_at is not None else None,
            attempt=row.attempt,
            session_operation_id=row.session_operation_id,
            session_operation_epoch=row.session_operation_epoch,
            user_message_id=UUID(row.user_message_id) if row.user_message_id is not None else None,
            failure_code=row.failure_code,
            settled_by=row.settled_by,
            result_schema=row.result_schema,
            result_json=row.result_json,
            result_sha256=row.result_sha256,
            request_json=request_json,
        )
    except (AuditIntegrityError, ValueError, TypeError, ValidationError) as exc:
        raise ComposerOperationDamagedError("composer operation row violates its owned record contract") from exc
    if record.status in ("completed", "failed") and (
        record.result_json is None or composer_operation_result_hash(record.result_json) != record.result_sha256
    ):
        raise ComposerOperationDamagedError("composer operation result digest mismatch")
    return record


# A stored value that the driver cannot load raises ValueError, TypeError or DataError.
_NOT_UTF8 = "composer operation row holds text that is not UTF-8"


def _as_bytes(columns: Sequence[ColumnElement[Any]]) -> tuple[ColumnElement[Any], ...]:
    """Select every value as its stored bytes.

    SQLite does not check that stored text is UTF-8. Its driver reports text
    that is not as OperationalError, the type of a lost or locked database.
    Bytes always load, so a second read of the same rows tells the two apart:
    it fails as well when the database is at fault, and shows the text when
    the row is.
    """
    return tuple(sql_cast(column, LargeBinary) for column in columns)


def _is_utf8(value: bytes) -> bool:
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _hold_other_text(rows: Sequence[Row[Any]]) -> bool:
    """Report whether any value read by ``_as_bytes`` is not UTF-8."""
    return any(value is not None and not _is_utf8(value) for row in rows for value in row)


def _read(conn: Connection, session_id: UUID, operation_id: str | None, *, body: bool = False) -> Row[Any] | None:
    """Read one operation; without an id, the session's queued or running one."""
    columns = tuple(jobs.c) if body else _SCANNED_COLUMNS
    own = (
        _key(session_id, operation_id)
        if operation_id is not None
        else (jobs.c.session_id == str(session_id), jobs.c.status.in_(("queued", "running")))
    )
    try:
        return conn.execute(select(*columns).where(*own).limit(1)).one_or_none()
    except (ValueError, TypeError, DataError) as exc:
        raise ComposerOperationDamagedError("composer operation row holds a value that cannot be loaded") from exc
    except OperationalError as exc:
        if conn.dialect.name != "sqlite" or not _hold_other_text(conn.execute(select(*_as_bytes(columns)).where(*own).limit(1)).all()):
            raise
        raise ComposerOperationDamagedError(_NOT_UTF8) from exc


def _decode_stored_row(row: Row[Any]) -> ComposerOperationRecord:
    """Decode one scanned row; scans and the admission count share this rule of what is damaged."""
    _stored_session_id(row)
    return _record_from_row(row)


# What decoding a damaged row raises. Any other failure, such as a lost
# connection, propagates: it says nothing about the row.
_DAMAGED_ROW_ERRORS = (AuditIntegrityError, ValueError, TypeError, DataError)


@final
@dataclass(frozen=True, slots=True)
class _OtherText:
    """Stored text that is not UTF-8, held as its bytes."""

    raw: bytes


# A scanned row's session and operation identity, exactly as stored.
type _StoredKey = tuple[object, object]
type _DecodedRow = tuple[_StoredKey, ComposerOperationRecord | Exception]
type _DamagedRows = list[tuple[_StoredKey, Exception]]


def _decode_or_damage(row: Row[Any]) -> ComposerOperationRecord | Exception:
    try:
        return _decode_stored_row(row)
    except _DAMAGED_ROW_ERRORS as exc:
        return exc


def _stored_value(value: object) -> ColumnElement[Any]:
    """Bind an identity as it was stored."""
    return sql_cast(literal(value.raw, LargeBinary), Text) if type(value) is _OtherText else literal(value)


def _stored_key(key: _StoredKey) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return jobs.c.session_id == _stored_value(key[0]), jobs.c.operation_id == _stored_value(key[1])


def _next_page(
    columns: Sequence[ColumnElement[Any]], predicates: Sequence[ColumnElement[bool]], after: _StoredKey | None
) -> Select[tuple[Any, ...]]:
    """Select one page of matching rows, oldest first, starting behind ``after``."""
    query = select(*columns).where(*predicates)
    if after is not None:
        # The creation time is compared inside the database, because a damaged
        # one cannot be loaded here.
        session_id, operation_id = _stored_value(after[0]), _stored_value(after[1])
        cursor = jobs.alias()
        created_at = (
            select(cursor.c.created_at).where(cursor.c.session_id == session_id, cursor.c.operation_id == operation_id).scalar_subquery()
        )
        query = query.where(
            tuple_(jobs.c.created_at, jobs.c.operation_id, jobs.c.session_id) > tuple_(created_at, operation_id, session_id)
        )
    return query.order_by(jobs.c.created_at, jobs.c.operation_id, jobs.c.session_id).limit(_STORED_ROW_PAGE_SIZE)


def _identity_columns(dialect_name: str) -> tuple[ColumnElement[Any], ...]:
    """Select what ``_identity_as_stored`` reads; SQLite also gives each value's storage class and bytes."""
    identity = (jobs.c.session_id, jobs.c.operation_id)
    if dialect_name != "sqlite":
        return identity
    return tuple(part for column in identity for part in (func.typeof(column), sql_cast(column, LargeBinary)))


def _identity_as_stored(row: Row[Any]) -> _StoredKey:
    values = tuple(row)
    if len(values) == 2:
        return values[0], values[1]
    session_id, operation_id = (
        raw if storage != "text" else raw.decode("utf-8") if _is_utf8(raw) else _OtherText(raw) for storage, raw in (values[:2], values[2:])
    )
    return session_id, operation_id


def _decode_each_alone(
    conn: Connection, predicates: Sequence[ColumnElement[bool]], after: _StoredKey | None, *, unread: Exception
) -> tuple[tuple[_StoredKey, ...], list[_DecodedRow]]:
    """Decode a page that ``unread`` kept from loading whole, one row at a time.

    One value the driver cannot load hides the whole page. An operational
    error is taken for damage only where a row's own bytes show it, and
    propagates when no row accounts for it.
    """
    explained = not isinstance(unread, OperationalError)
    identities = conn.execute(_next_page(_identity_columns(conn.dialect.name), predicates, after)).all()
    keys = tuple(_identity_as_stored(row) for row in identities)
    decoded: list[_DecodedRow] = []
    for key in keys:
        own = _stored_key(key)
        try:
            stored = conn.execute(select(*_SCANNED_COLUMNS).where(*own).limit(1)).one_or_none()
        except (ValueError, TypeError, DataError) as exc:
            decoded.append((key, exc))
            continue
        except OperationalError:
            if conn.dialect.name != "sqlite" or not _hold_other_text(
                conn.execute(select(*_as_bytes(_SCANNED_COLUMNS)).where(*own).limit(1)).all()
            ):
                raise
            explained = True
            decoded.append((key, ComposerOperationDamagedError(_NOT_UTF8)))
            continue
        if stored is not None:
            decoded.append((key, _decode_or_damage(stored)))
    if not explained:
        raise unread
    return keys, decoded


def _sound_records(
    conn: Connection, *predicates: ColumnElement[bool], limit: int, damaged: _DamagedRows
) -> tuple[ComposerOperationRecord, ...]:
    """Read up to ``limit`` sound records, passing over the damaged rows among them."""
    records: list[ComposerOperationRecord] = []
    after: _StoredKey | None = None
    passed: set[_StoredKey] = set()
    lost_cursors: set[_StoredKey] = set()
    while True:
        try:
            rows = conn.execute(_next_page(_SCANNED_COLUMNS, predicates, after)).all()
        except (ValueError, TypeError, DataError, OperationalError) as exc:
            if isinstance(exc, OperationalError) and conn.dialect.name != "sqlite":
                # Only SQLite's driver reports damaged text with this type. Here
                # the database is at fault, and the connection may be gone.
                raise
            keys, page = _decode_each_alone(conn, predicates, after, unread=exc)
        else:
            keys = tuple((row.session_id, row.operation_id) for row in rows)
            page = [(key, _decode_or_damage(row)) for key, row in zip(keys, rows, strict=True)]
        for key, decoded in page:
            if key in passed:
                continue
            passed.add(key)
            if isinstance(decoded, Exception):
                damaged.append((key, decoded))
                continue
            records.append(decoded)
            if len(records) == limit:
                return tuple(records)
        # The page is measured by the rows it found, not by those still there
        # when each was read alone.
        if len(keys) == _STORED_ROW_PAGE_SIZE:
            after = keys[-1]
            continue
        if after is None or conn.execute(select(literal(1)).where(*_stored_key(after)).limit(1)).one_or_none() is not None:
            return tuple(records)
        # The row this page started behind was deleted with its session, so
        # the page says nothing about the rows after it. Start over; rows
        # already passed do not count twice.
        if after in lost_cursors:
            raise AuditIntegrityError("composer operation scan found a deleted row again")
        lost_cursors.add(after)
        after = None


def _count_toward_capacity(conn: Connection, *, limit: int, damaged: _DamagedRows) -> int:
    """Count queued and running operations up to ``limit``, without the damaged ones.

    A damaged row never runs, so it holds no capacity; it still blocks its own
    session through the one-operation index. The rows are decoded only when
    the plain count reaches the limit.
    """
    nonterminal = jobs.c.status.in_(("queued", "running"))
    stored = int(
        conn.execute(select(func.count()).select_from(select(jobs.c.operation_id).where(nonterminal).limit(limit).subquery())).scalar_one()
    )
    return stored if stored < limit else len(_sound_records(conn, nonterminal, limit=limit, damaged=damaged))


def _loggable_identity(value: object) -> str:
    """Name a damaged row's identity in a log only when it is a canonical UUID."""
    try:
        return value if type(value) is str and str(UUID(value)) == value else "not a canonical UUID"
    except ValueError:
        return "not a canonical UUID"


def _read_at_database_now(
    conn: Connection, session_id: UUID, operation_id: str, columns: tuple[Any, ...]
) -> tuple[Row[Any] | None, datetime]:
    """Read the row and the database clock in one statement on one connection.

    The clock is one more column of the same SELECT, so a found row costs one
    round trip instead of two and its time is still the database's (ADR-047).
    Without a row there is no select list to carry it, so the clock is read
    on its own exactly as before.
    """
    own = _key(session_id, operation_id)
    try:
        row = conn.execute(select(*columns, database_now_column(conn.dialect.name)).where(*own).limit(1)).one_or_none()
    except (ValueError, TypeError, DataError) as exc:
        raise ComposerOperationDamagedError("composer operation row holds a value that cannot be loaded") from exc
    except OperationalError as exc:
        if conn.dialect.name != "sqlite" or not _hold_other_text(conn.execute(select(*_as_bytes(columns)).where(*own).limit(1)).all()):
            raise
        raise ComposerOperationDamagedError(_NOT_UTF8) from exc
    if row is None:
        return None, database_now(conn)
    return row, database_now_value(row.database_now)


def _saved_failure_revisions(
    conn: Connection, session_id: UUID, records: tuple[ComposerOperationRecord, ...]
) -> dict[str, ComposerOperationSavedRevisions]:
    """Aggregate only the returned operations' own fences, never later session edits."""
    operation_fences = tuple(record.session_operation_id for record in records if record.session_operation_id is not None)
    if not operation_fences:
        return {}
    states = composition_states_table
    progress = (
        select(
            states.c.creator_operation_id.label("fence_id"),
            func.count().label("saved_count"),
            func.max(states.c.version).label("latest_version"),
        )
        .where(states.c.session_id == str(session_id), states.c.creator_operation_id.in_(operation_fences))
        .group_by(states.c.creator_operation_id)
        .subquery()
    )
    rows = conn.execute(
        select(progress.c.fence_id, progress.c.saved_count, progress.c.latest_version, states.c.id)
        .join(
            states,
            and_(states.c.creator_operation_id == progress.c.fence_id, states.c.version == progress.c.latest_version),
        )
        .where(states.c.session_id == str(session_id))
    ).all()
    try:
        return {
            row.fence_id: ComposerOperationSavedRevisions(
                attribution="fenced", count=row.saved_count, latest_state_id=UUID(row.id), latest_version=row.latest_version
            )
            for row in rows
        }
    except ValueError as exc:
        raise AuditIntegrityError("Invalid operation-owned saved revision projection") from exc


def _failure_outcome(record: ComposerOperationRecord, saved: ComposerOperationSavedRevisions) -> ComposerOperationFailureOutcome:
    if record.status != "failed" or record.settled_at is None or record.result_json is None:
        raise AuditIntegrityError("Failure projection requires a sealed failed operation")
    error = ComposerOperationError.model_validate_json(record.result_json, strict=True)
    category = (
        cast(ComposerOperationPublicFailureType, error.error_type) if error.error_type in COMPOSER_OPERATION_PUBLIC_FAILURE_TYPES else None
    )
    return ComposerOperationFailureOutcome(
        session_id=record.session_id,
        operation_id=record.operation_id,
        kind=record.kind,
        user_message_id=record.user_message_id,
        settled_at=record.settled_at,
        failure_code=error.failure_code,
        error_type=category,
        diagnostic_id=error.diagnostic_id,
        request_id=record.request_id,
        saved_revisions=saved,
    )


def get_composer_operation_for_start_on_connection(conn: Connection, claim: ComposerOperationClaim) -> ComposerOperationRecord:
    row = _read(conn, claim.session_id, claim.operation_id, body=True)
    if (
        row is None
        or not _claim_matches(row, claim)
        or row.claim_expires_at is None
        or restore_utc(row.claim_expires_at) <= database_now(conn)
    ):
        raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)
    if row.cancel_requested_at is not None:
        raise ComposerOperationCancelledBeforeStart(claim)
    return _record_from_row(row, request_json=row.request_json)


def _claim_matches(row: Row[Any], claim: ComposerOperationClaim) -> bool:
    return bool(row.status == "queued" and row.claim_token == claim.claim_token and row.attempt == claim.attempt)


def _binding(row: Row[Any], *, kind: ComposerOperationKind, request_hash: str, actor_user_id: str, base_state_id: UUID | None) -> None:
    if (
        row.kind != kind
        or row.request_hash != request_hash
        or row.actor_user_id != actor_user_id
        or row.base_state_id != (str(base_state_id) if base_state_id else None)
    ):
        raise ComposerOperationConflictError(session_id=UUID(row.session_id), operation_id=row.operation_id)


def _require_owner(conn: Connection, *, session_id: UUID, actor_user_id: str, auth_provider_type: str) -> None:
    row = conn.execute(
        select(sessions_table.c.user_id, sessions_table.c.auth_provider_type, sessions_table.c.archived_at)
        .where(sessions_table.c.id == str(session_id))
        .limit(1)
    ).one_or_none()
    if row is None or row.archived_at is not None or row.user_id != actor_user_id or row.auth_provider_type != auth_provider_type:
        raise ComposerOperationPreconditionRefused(
            error=ComposerOperationError(
                http_status=404, failure_code="http_error", error_type=None, body={"detail": "Session not found"}, diagnostic_id=None
            )
        )


class _ComposerTerminalValues(TypedDict, total=False):
    status: Literal["failed", "completed"]
    request_json: None
    claim_token: None
    claim_expires_at: None
    failure_code: str | None
    settled_by: ComposerOperationSettledBy
    result_schema: str
    result_json: str
    result_sha256: str
    settled_at: datetime
    updated_at: datetime
    cancel_requested_at: NotRequired[datetime]


def _terminal_values(
    outcome: MessageWithStateResponse | ComposerOperationError, *, now: datetime, settled_by: ComposerOperationSettledBy
) -> _ComposerTerminalValues:
    failed = isinstance(outcome, ComposerOperationError)
    encoded = canonical_json(outcome.model_dump(mode="json"))
    return {
        "status": "failed" if failed else "completed",
        "request_json": None,
        "claim_token": None,
        "claim_expires_at": None,
        "failure_code": outcome.failure_code if isinstance(outcome, ComposerOperationError) else None,
        "settled_by": settled_by,
        "result_schema": COMPOSER_OPERATION_RESULT_SCHEMA_ERROR if failed else COMPOSER_OPERATION_RESULT_SCHEMA_SUCCESS,
        "result_json": encoded,
        "result_sha256": composer_operation_result_hash(encoded),
        "settled_at": now,
        "updated_at": now,
    }


def _select_failure_on_connection(
    row: Row[Any], failure: ComposerOperationError, *, now: datetime, authoritative_failure: bool
) -> ComposerOperationError:
    if authoritative_failure:
        return failure
    if row.cancel_requested_at is not None:
        body: dict[str, JsonValue] = {"error_type": "request_cancelled", "detail": "The composer request was stopped."}
        body["request_id"] = row.request_id
        return ComposerOperationError(
            http_status=499, failure_code="request_cancelled", error_type="request_cancelled", body=body, diagnostic_id=None
        )
    if restore_utc(row.deadline_at) <= now:
        body = {
            "error_type": "composer_operation_deadline_expired",
            "detail": "The composer request timed out. Reload to review the current session state before resubmitting.",
            "timeout_seconds": (restore_utc(row.deadline_at) - restore_utc(row.created_at)).total_seconds(),
        }
        body["request_id"] = row.request_id
        return ComposerOperationError(
            http_status=504,
            failure_code="deadline_expired",
            error_type="composer_operation_deadline_expired",
            body=body,
            diagnostic_id=None,
        )
    return failure


@final
class ComposerAsyncOperationAuthority:
    def __init__(self, engine: Engine, *, owner_instance_id: str, claim_lease_seconds: int) -> None:
        if engine.dialect.name not in ("sqlite", "postgresql") or not owner_instance_id.strip() or not 5 <= claim_lease_seconds <= 600:
            raise ValueError("invalid composer operation authority configuration")
        self._engine = engine
        self._owner_instance_id = owner_instance_id
        self._claim_lease_seconds = claim_lease_seconds
        # Damaged rows this process has reported, each with the time to read it again.
        self._damaged_rows: dict[_StoredKey, float] = {}
        self._damaged_rows_lock = threading.Lock()

    def admit(
        self,
        *,
        quota: ComposerQuotaAdmission,
        session_id: UUID,
        operation_id: str,
        kind: ComposerOperationKind,
        request_hash: str,
        actor_user_id: str,
        request_id: str | None,
        base_state_id: UUID | None,
        request_json: str,
        deadline_seconds: float,
        max_nonterminal: int,
        auth_provider_type: str,
    ) -> tuple[ComposerOperationRecord, bool]:
        _identity(session_id, operation_id)
        _bounded(max_nonterminal)
        if (
            not math.isfinite(deadline_seconds)
            or deadline_seconds <= 0
            or len(request_json.encode("utf-8")) > COMPOSER_OPERATION_REQUEST_JSON_MAX_LENGTH
        ):
            raise ValueError("invalid composer request budget or encoded size")
        request: SendMessageRequest | RecomposeRequest
        if kind == "compose_message":
            request = SendMessageRequest.model_validate_json(request_json)
        elif kind == "compose_recompose":
            request = RecomposeRequest.model_validate_json(request_json)
        else:
            raise ValueError("invalid composer operation kind")
        if (
            request.operation_id != operation_id
            or request.state_id != base_state_id
            or composer_operation_request_hash(session_id=session_id, kind=kind, request=request) != request_hash
        ):
            raise ValueError("composer request does not match its immutable admission binding")
        if type(quota) is not ComposerQuotaAdmission:
            raise TypeError("Composer admission requires exact SQL quota configuration")
        # Cleanup completes before the session lock. Admission then takes the
        # session lock before its bucket lock, and commits both effects once.
        quota.prepare(self._engine)
        with locked_session_transaction(self._engine, str(session_id)) as conn:
            _require_owner(conn, session_id=session_id, actor_user_id=actor_user_id, auth_provider_type=auth_provider_type)
            old = _read(conn, session_id, operation_id)
            if old is not None:
                recorded = _record_from_row(old)
                _binding(old, kind=kind, request_hash=request_hash, actor_user_id=actor_user_id, base_state_id=base_state_id)
                return recorded, False
            if conflict := _run_conflict(conn, str(session_id), database_now(conn)):
                raise conflict
            damaged: _DamagedRows = []
            count = _count_toward_capacity(conn, limit=max_nonterminal, damaged=damaged)
            self._report_damaged(damaged)
            if count >= max_nonterminal:
                raise ComposerOperationCapacityError(retry_after_seconds=5)
            if (
                base_state_id is not None
                and conn.execute(
                    select(composition_states_table.c.id)
                    .where(composition_states_table.c.id == str(base_state_id), composition_states_table.c.session_id == str(session_id))
                    .limit(1)
                ).one_or_none()
                is None
            ):
                raise ComposerOperationPreconditionRefused(
                    error=ComposerOperationError(
                        http_status=404, failure_code="http_error", error_type=None, body={"detail": "State not found"}, diagnostic_id=None
                    )
                )
            now = database_now(conn)
            try:
                with conn.begin_nested():
                    conn.execute(
                        insert(jobs).values(
                            session_id=str(session_id),
                            operation_id=operation_id,
                            kind=kind,
                            status="queued",
                            request_hash=request_hash,
                            actor_user_id=actor_user_id,
                            request_id=request_id,
                            base_state_id=str(base_state_id) if base_state_id else None,
                            request_json=request_json,
                            deadline_at=now + timedelta(seconds=deadline_seconds),
                            attempt=0,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            except IntegrityError:
                old = _read(conn, session_id, operation_id)
                if old is not None:
                    recorded = _record_from_row(old)
                    _binding(old, kind=kind, request_hash=request_hash, actor_user_id=actor_user_id, base_state_id=base_state_id)
                    return recorded, False
                live = _read(conn, session_id, None)
                if live is not None:
                    # A damaged operation is not in progress and never ends, so
                    # decoding it refuses this session with its own reason.
                    active = _record_from_row(live)
                    raise ComposerOperationActiveError(session_id=session_id, operation_id=active.operation_id, kind=active.kind) from None
                raise
            inserted = _read(conn, session_id, operation_id)
            if inserted is None:
                raise AuditIntegrityError("admitted composer operation vanished")
            # Outside insertion's conflict handler: quota denial or SQL failure
            # rolls back the outer transaction, including this uncommitted job.
            quota.check_on_connection(conn, actor_user_id)
            return _record_from_row(inserted), True

    def get(self, *, session_id: UUID, operation_id: str) -> ComposerOperationRecord | None:
        return self.get_with_database_now(session_id=session_id, operation_id=operation_id)[0]

    def get_with_database_now(self, *, session_id: UUID, operation_id: str) -> tuple[ComposerOperationRecord | None, datetime]:
        _identity(session_id, operation_id)
        with self._engine.connect() as conn:
            row, now = _read_at_database_now(conn, session_id, operation_id, _SCANNED_COLUMNS)
            return (_record_from_row(row) if row is not None else None), now

    def get_for_turn(self, *, session_id: UUID, operation_id: str) -> ComposerOperationRecord | None:
        _identity(session_id, operation_id)
        with self._engine.connect() as conn:
            row = _read(conn, session_id, operation_id, body=True)
            return _record_from_row(row, request_json=row.request_json) if row is not None else None

    def list_failure_outcomes(
        self,
        *,
        session_id: UUID,
        actor_user_id: str,
        limit: int = 50,
        cursor: ComposerOperationFailureCursor | None = None,
        operation_id: str | None = None,
    ) -> tuple[tuple[ComposerOperationFailureOutcome, ...], ComposerOperationFailureCursor | None]:
        """Read a bounded authenticated projection; cursors never confer authority."""
        if type(session_id) is not UUID or type(actor_user_id) is not str or not actor_user_id:
            raise ValueError("Failure history requires session and actor identities")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Failure history limit must be between 1 and 100")
        if operation_id is not None:
            _identity(session_id, operation_id)
            if cursor is not None:
                raise ValueError("Exact operation lookup cannot be paginated")
        if cursor is not None and type(cursor) is not ComposerOperationFailureCursor:
            raise TypeError("Failure history cursor must be an owned cursor")
        predicates: list[ColumnElement[bool]] = [
            jobs.c.session_id == str(session_id),
            jobs.c.actor_user_id == actor_user_id,
            jobs.c.status == "failed",
        ]
        if operation_id is not None:
            predicates.append(jobs.c.operation_id == operation_id)
        if cursor is not None:
            predicates.append(
                or_(
                    jobs.c.settled_at < cursor.settled_at,
                    and_(jobs.c.settled_at == cursor.settled_at, jobs.c.operation_id < cursor.operation_id),
                )
            )
        newest_first = (jobs.c.settled_at.desc(), jobs.c.operation_id.desc())
        with self._engine.connect() as conn:
            try:
                rows = conn.execute(select(*_SCANNED_COLUMNS).where(*predicates).order_by(*newest_first).limit(limit + 1)).all()
            except (ValueError, TypeError, DataError) as exc:
                raise ComposerOperationDamagedError("composer operation row holds a value that cannot be loaded") from exc
            except OperationalError as exc:
                if conn.dialect.name != "sqlite" or not _hold_other_text(
                    conn.execute(select(*_as_bytes(_SCANNED_COLUMNS)).where(*predicates).order_by(*newest_first).limit(limit + 1)).all()
                ):
                    raise
                raise ComposerOperationDamagedError(_NOT_UTF8) from exc
            records = tuple(_record_from_row(row) for row in rows)
            selected = records[:limit]
            progress = _saved_failure_revisions(conn, session_id, selected)
            outcomes = []
            for record in selected:
                if record.session_operation_id is None:
                    saved = ComposerOperationSavedRevisions(attribution="unstarted", count=0, latest_state_id=None, latest_version=None)
                elif record.session_operation_id in progress:
                    saved = progress[record.session_operation_id]
                else:
                    saved = ComposerOperationSavedRevisions(attribution="fenced", count=0, latest_state_id=None, latest_version=None)
                outcomes.append(_failure_outcome(record, saved))
            next_cursor = None
            if len(records) > limit:
                last = selected[-1]
                if last.settled_at is None:
                    raise AuditIntegrityError("Failed operation has no settlement time")
                next_cursor = ComposerOperationFailureCursor(settled_at=last.settled_at, operation_id=last.operation_id)
            return tuple(outcomes), next_cursor

    def claim_next(self, *, limit: int) -> tuple[ComposerOperationClaim, ...]:
        _bounded(limit)
        damaged: _DamagedRows = []
        with self._engine.connect() as conn:
            now = database_now(conn)
            candidates = _sound_records(
                conn,
                jobs.c.status == "queued",
                jobs.c.cancel_requested_at.is_(None),
                jobs.c.deadline_at > now,
                or_(jobs.c.claim_token.is_(None), jobs.c.claim_expires_at <= now),
                ~select(fences.c.session_id)
                .where(fences.c.session_id == jobs.c.session_id, fences.c.released_at.is_(None), fences.c.lease_expires_at > now)
                .where(fences.c.operation_kind != SessionOperationKind.EXECUTE.value)
                .exists(),
                select(sessions_table.c.id)
                .where(sessions_table.c.id == jobs.c.session_id, sessions_table.c.archived_at.is_(None))
                .exists(),
                self._not_known_damaged(),
                limit=limit,
                damaged=damaged,
            )
        self._report_damaged(damaged)
        claims: list[ComposerOperationClaim] = []
        for candidate in candidates:
            sid = candidate.session_id
            with locked_session_transaction(self._engine, str(sid)) as conn:
                now = database_now(conn)
                # Only what the claim writes from: the job decodes the body under its own claim.
                query = (
                    select(jobs.c.operation_id, jobs.c.attempt)
                    .where(*_key(sid, candidate.operation_id), jobs.c.status == "queued")
                    .limit(1)
                )
                if conn.dialect.name == "postgresql":
                    query = query.with_for_update(skip_locked=True)
                row = conn.execute(query).one_or_none()
                if row is None:
                    continue
                token = secrets.token_urlsafe(32)
                result = conn.execute(
                    update(jobs)
                    .where(
                        *_key(sid, candidate.operation_id),
                        jobs.c.status == "queued",
                        jobs.c.attempt == row.attempt,
                        jobs.c.cancel_requested_at.is_(None),
                        jobs.c.deadline_at > now,
                        or_(jobs.c.claim_token.is_(None), jobs.c.claim_expires_at <= now),
                        ~select(fences.c.session_id)
                        .where(fences.c.session_id == str(sid), fences.c.released_at.is_(None), fences.c.lease_expires_at > now)
                        .where(fences.c.operation_kind != SessionOperationKind.EXECUTE.value)
                        .exists(),
                        select(sessions_table.c.id).where(sessions_table.c.id == str(sid), sessions_table.c.archived_at.is_(None)).exists(),
                    )
                    .values(
                        claim_token=token,
                        claim_owner_instance_id=self._owner_instance_id,
                        claim_expires_at=now + timedelta(seconds=self._claim_lease_seconds),
                        attempt=row.attempt + 1,
                        updated_at=now,
                    )
                )
                if result.rowcount == 1:
                    claims.append(
                        ComposerOperationClaim(session_id=sid, operation_id=row.operation_id, claim_token=token, attempt=row.attempt + 1)
                    )
        return tuple(claims)

    def renew_claim(self, claim: ComposerOperationClaim) -> ComposerOperationRecord:
        with locked_session_transaction(self._engine, str(claim.session_id)) as conn:
            now = database_now(conn)
            result = conn.execute(
                update(jobs)
                .where(
                    *_key(claim.session_id, claim.operation_id),
                    jobs.c.status == "queued",
                    jobs.c.claim_token == claim.claim_token,
                    jobs.c.attempt == claim.attempt,
                    jobs.c.claim_owner_instance_id == self._owner_instance_id,
                    jobs.c.claim_expires_at > now,
                )
                .values(claim_expires_at=now + timedelta(seconds=self._claim_lease_seconds), updated_at=now)
            )
            if result.rowcount != 1:
                raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)
            row = _read(conn, claim.session_id, claim.operation_id)
            if row is None:
                raise AuditIntegrityError("renewed operation missing")
            return _record_from_row(row)

    def release_claim(self, claim: ComposerOperationClaim) -> None:
        with locked_session_transaction(self._engine, str(claim.session_id)) as conn:
            result = conn.execute(
                update(jobs)
                .where(
                    *_key(claim.session_id, claim.operation_id),
                    jobs.c.status == "queued",
                    jobs.c.claim_token == claim.claim_token,
                    jobs.c.attempt == claim.attempt,
                    jobs.c.claim_owner_instance_id == self._owner_instance_id,
                )
                .values(claim_token=None, claim_owner_instance_id=None, claim_expires_at=None, updated_at=database_now(conn))
            )
            if result.rowcount != 1:
                raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)

    def request_cancel(
        self, *, session_id: UUID, operation_id: str, cancelled_failure: ComposerOperationCancelledFailure
    ) -> ComposerOperationRecord | None:
        with locked_session_transaction(self._engine, str(session_id)) as conn:
            row = _read(conn, session_id, operation_id)
            if row is None:
                return None
            # A damaged operation is refused before anything is written.
            current = _record_from_row(row)
            if current.status in ("completed", "failed"):
                return current
            now = database_now(conn)
            values: _ComposerTerminalValues = {"cancel_requested_at": row.cancel_requested_at or now, "updated_at": now}
            if row.status == "queued" and row.claim_token is None:
                values.update(_terminal_values(cancelled_failure(request_id=row.request_id), now=now, settled_by="request_cancel"))
            conn.execute(update(jobs).where(*_key(session_id, operation_id), jobs.c.status == row.status).values(**values))
            updated = _read(conn, session_id, operation_id)
            if updated is None:
                raise AuditIntegrityError("cancelled operation missing")
            return _record_from_row(updated)

    def settle_unstarted(
        self,
        claim_or_none: ComposerOperationClaim | None,
        *,
        session_id: UUID,
        operation_id: str,
        failure: ComposerOperationError,
        authoritative_failure: bool = False,
    ) -> ComposerOperationRecord:
        _identity(session_id, operation_id)
        if type(failure) is not ComposerOperationError or type(authoritative_failure) is not bool:
            raise TypeError("queued settlement requires owned failure and nominal evidence classification")
        if claim_or_none is not None and (
            type(claim_or_none) is not ComposerOperationClaim
            or claim_or_none.session_id != session_id
            or claim_or_none.operation_id != operation_id
        ):
            raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id)
        with locked_session_transaction(self._engine, str(session_id)) as conn:
            row = _read(conn, session_id, operation_id)
            if row is not None and row.status in ("completed", "failed"):
                return _record_from_row(row)
            now = database_now(conn)
            if row is None or row.status != "queued":
                raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id)
            predicates = [*_key(session_id, operation_id), jobs.c.status == "queued"]
            if claim_or_none is None:
                if row.claim_token is not None and row.claim_expires_at is not None and restore_utc(row.claim_expires_at) > now:
                    raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id)
                predicates.append(or_(jobs.c.claim_token.is_(None), jobs.c.claim_expires_at <= now))
            else:
                if (
                    not _claim_matches(row, claim_or_none)
                    or row.claim_owner_instance_id != self._owner_instance_id
                    or row.claim_expires_at is None
                    or restore_utc(row.claim_expires_at) <= now
                ):
                    raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id, attempt=claim_or_none.attempt)
                predicates.extend(
                    (
                        jobs.c.claim_token == claim_or_none.claim_token,
                        jobs.c.attempt == claim_or_none.attempt,
                        jobs.c.claim_owner_instance_id == self._owner_instance_id,
                        jobs.c.claim_expires_at > now,
                    )
                )
            if failure.error_type == ComposerOperationDamagedError.request_error_type:
                # Only a sound envelope may lose its unreadable body.
                envelope = _record_from_row(row)
                failure = failure.model_copy(update={"body": {**failure.body, "request_id": envelope.request_id}})
            selected = _select_failure_on_connection(row, failure, now=now, authoritative_failure=authoritative_failure)
            if selected.failure_code == "deadline_expired" and (conflict := _run_conflict(conn, str(session_id), now)):
                from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error

                selected = project_composer_operation_error(conflict, request_id=row.request_id)
            result = conn.execute(
                update(jobs).where(*predicates).values(**_terminal_values(selected, now=now, settled_by="settle_unstarted"))
            )
            if result.rowcount != 1:
                raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id)
            settled = _read(conn, session_id, operation_id)
            if settled is None:
                raise AuditIntegrityError("settled operation missing")
            return _record_from_row(settled)

    def _not_known_damaged(self) -> ColumnElement[bool]:
        """Leave out damaged rows that need no new look yet; a scan passes over any other one."""
        now = time.monotonic()
        with self._damaged_rows_lock:
            known = (key for key, recheck_at in self._damaged_rows.items() if recheck_at > now and _OtherText not in map(type, key))
            rows = tuple(islice(known, _DAMAGED_ROWS_SKIPPED))
        return tuple_(jobs.c.session_id, jobs.c.operation_id).not_in(rows) if rows else true()

    def _report_damaged(self, damaged: _DamagedRows) -> None:
        """Report each damaged envelope or settlement dependency once in this process.

        The row is left exactly as stored: it never runs, its own reads still
        refuse it, and its session admits no new turn until it is repaired.
        """
        recheck_at = time.monotonic() + _DAMAGED_ROW_RECHECK_SECONDS
        for key, exc in damaged:
            with self._damaged_rows_lock:
                reported = key in self._damaged_rows
                self._damaged_rows[key] = recheck_at
                while len(self._damaged_rows) > _DAMAGED_ROWS_REPORTED:
                    del self._damaged_rows[next(iter(self._damaged_rows))]
            if not reported:
                slog.error(
                    "composer_operation.stored_row_set_aside",
                    session_id=_loggable_identity(key[0]),
                    operation_id=_loggable_identity(key[1]),
                    exc_class=type(exc).__name__,
                )

    def set_aside(self, record: ComposerOperationRecord, damage: Exception) -> None:
        """Leave one operation whose settlement met damaged stored state, as a scan leaves a row it cannot decode.

        The damage is that operation's or its session's alone. It is reported
        once, nothing stored is changed, and the scans pass the operation over
        until it is time to look at it again. A statement that got no answer
        is no damage and never comes here.
        """
        self._report_damaged([((str(record.session_id), record.operation_id), damage)])

    def list_expired_queued(self, *, limit: int) -> tuple[ComposerOperationRecord, ...]:
        _bounded(limit)
        damaged: _DamagedRows = []
        with self._engine.connect() as conn:
            now = database_now(conn)
            records = _sound_records(
                conn,
                jobs.c.status == "queued",
                or_(jobs.c.deadline_at <= now, jobs.c.cancel_requested_at.is_not(None)),
                or_(jobs.c.claim_token.is_(None), jobs.c.claim_expires_at <= now),
                self._not_known_damaged(),
                limit=limit,
                damaged=damaged,
            )
        self._report_damaged(damaged)
        return records

    def list_expired_running(self, *, limit: int) -> tuple[ComposerOperationRecord, ...]:
        _bounded(limit)
        damaged: _DamagedRows = []
        with self._engine.connect() as conn:
            now = database_now(conn)
            records = _sound_records(
                conn,
                jobs.c.status == "running",
                ~select(fences.c.session_id)
                .where(
                    fences.c.session_id == jobs.c.session_id,
                    fences.c.operation_id == jobs.c.session_operation_id,
                    fences.c.lease_token == jobs.c.session_operation_lease_token,
                    fences.c.operation_epoch == jobs.c.session_operation_epoch,
                    fences.c.released_at.is_(None),
                    fences.c.lease_expires_at > now,
                )
                .exists(),
                self._not_known_damaged(),
                limit=limit,
                damaged=damaged,
            )
        self._report_damaged(damaged)
        return records

    def count_nonterminal(self, *, limit: int) -> int:
        """Count what admission counts: queued and running operations that can still run."""
        _bounded(limit)
        damaged: _DamagedRows = []
        with self._engine.connect() as conn:
            count = _count_toward_capacity(conn, limit=limit, damaged=damaged)
        self._report_damaged(damaged)
        return count

    def settle_lost(
        self,
        *,
        session_operation_context: SessionOperationContext,
        session_id: UUID,
        operation_id: str,
        failure: ComposerOperationError,
        authoritative_failure: bool = False,
    ) -> ComposerOperationRecord:
        return self._settle_recovery(
            session_id=session_id,
            operation_id=operation_id,
            failure=failure,
            settled_by="settle_lost",
            authoritative_failure=authoritative_failure,
            recovery_context=session_operation_context,
        )

    def settle_own_lapsed(
        self,
        *,
        session_id: UUID,
        operation_id: str,
        owner_instance_id: str,
        failure: ComposerOperationError,
        authoritative_failure: bool = False,
        release_lapsed_fence: bool = False,
    ) -> ComposerOperationRecord:
        """Settle this instance's own job whose session fence has lapsed.

        With ``release_lapsed_fence`` the same transaction also releases that
        lapsed fence. Only the reaper passes it: by then no task of this
        process still holds the job's lease.
        """
        if owner_instance_id != self._owner_instance_id:
            raise ValueError("lapsed settlement must belong to this worker instance")
        if type(release_lapsed_fence) is not bool:
            raise TypeError("release_lapsed_fence must be an exact bool")
        return self._settle_recovery(
            session_id=session_id,
            operation_id=operation_id,
            failure=failure,
            settled_by="settle_own_lapsed",
            authoritative_failure=authoritative_failure,
            recovery_context=None,
            release_lapsed_fence=release_lapsed_fence,
        )

    def settle_lost_inactive_session(
        self,
        *,
        session_id: UUID,
        operation_id: str,
        failure: ComposerOperationError,
        authoritative_failure: bool = False,
    ) -> ComposerOperationRecord:
        return self._settle_recovery(
            session_id=session_id,
            operation_id=operation_id,
            failure=failure,
            settled_by="settle_lost_inactive_session",
            authoritative_failure=authoritative_failure,
            recovery_context=None,
        )

    def _settle_recovery(
        self,
        *,
        session_id: UUID,
        operation_id: str,
        failure: ComposerOperationError,
        settled_by: ComposerOperationSettledBy,
        recovery_context: SessionOperationContext | None,
        authoritative_failure: bool,
        release_lapsed_fence: bool = False,
    ) -> ComposerOperationRecord:
        _identity(session_id, operation_id)
        if release_lapsed_fence and settled_by != "settle_own_lapsed":
            raise AuditIntegrityError("only an own lapsed settlement may release its fence")
        if type(failure) is not ComposerOperationError or type(authoritative_failure) is not bool:
            raise TypeError("recovery settlement requires owned failure and nominal evidence classification")
        if recovery_context is not None and type(recovery_context) is not SessionOperationContext:
            raise TypeError("recovery settlement requires an exact SessionOperationContext")
        with locked_session_transaction(self._engine, str(session_id)) as conn:
            row = _read(conn, session_id, operation_id)
            if row is not None and row.status in ("completed", "failed"):
                return _record_from_row(row)
            now = database_now(conn)
            if row is None or row.status != "running":
                raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id)
            fence = _lease_row(conn, str(session_id), for_update=True)
            session = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(session_id))).one_or_none()
            exact_old = (
                fence is not None
                and fence.operation_id == row.session_operation_id
                and fence.lease_token == row.session_operation_lease_token
                and fence.operation_epoch == row.session_operation_epoch
            )
            valid = False
            if settled_by == "settle_lost_inactive_session":
                valid = session is not None and session.archived_at is not None
            elif settled_by == "settle_own_lapsed":
                valid = (
                    exact_old
                    and fence is not None
                    and fence.released_at is None
                    and restore_utc(fence.lease_expires_at) <= now
                    and row.claim_owner_instance_id == self._owner_instance_id
                )
                # The job's exact fence must be this instance's COMPOSE fence. A
                # mismatch is corrupt stored state, never a lost race.
                if (
                    valid
                    and fence is not None
                    and (fence.operation_kind != SessionOperationKind.COMPOSE.value or fence.owner_instance_id != self._owner_instance_id)
                ):
                    raise AuditIntegrityError("own lapsed settlement found its exact fence bound to another kind or owner")
            elif recovery_context is not None and fence is not None:
                f = recovery_context.fence
                valid = (
                    recovery_context.operation_kind is SessionOperationKind.COMPOSE
                    and fence.operation_kind == SessionOperationKind.COMPOSE.value
                    and fence.owner_instance_id == self._owner_instance_id
                    and f.session_id == str(session_id)
                    and f.operation_id == fence.operation_id
                    and f.lease_token == fence.lease_token
                    and f.operation_epoch == fence.operation_epoch
                    and fence.operation_epoch > row.session_operation_epoch
                    and fence.released_at is None
                    and restore_utc(fence.lease_expires_at) > now
                )
            if not valid:
                raise ComposerOperationFenceLost(session_id=session_id, operation_id=operation_id, attempt=row.attempt)
            failure = _select_failure_on_connection(row, failure, now=now, authoritative_failure=authoritative_failure)
            conn.execute(
                update(jobs)
                .where(*_key(session_id, operation_id), jobs.c.status == "running")
                .values(**_terminal_values(failure, now=now, settled_by=settled_by))
            )
            _retire_unpublished_work(conn, session_id=str(session_id), failed_fence=row.session_operation_id, now=now)
            if release_lapsed_fence:
                # The arm above proved this exact lapsed, unreleased fence belongs
                # to the job just settled; release it in the same transaction.
                if fence is None:
                    raise AuditIntegrityError("own lapsed settlement lost its fence row")
                expiry = fences.c.lease_expires_at
                released = conn.execute(
                    update(fences)
                    .where(
                        fences.c.session_id == fence.session_id,
                        fences.c.operation_id == fence.operation_id,
                        fences.c.lease_token == fence.lease_token,
                        fences.c.operation_epoch == fence.operation_epoch,
                        fences.c.operation_kind == SessionOperationKind.COMPOSE.value,
                        fences.c.owner_instance_id == self._owner_instance_id,
                        fences.c.released_at.is_(None),
                    )
                    .values(lease_expires_at=case((expiry > now, now), else_=expiry), released_at=now)
                )
                if released.rowcount != 1:
                    raise AuditIntegrityError("own lapsed settlement could not release its locked fence")
            settled = _read(conn, session_id, operation_id)
            if settled is None:
                raise AuditIntegrityError("recovery settlement missing")
            return _record_from_row(settled)


async def admit_composer_operation(
    authority: ComposerAsyncOperationAuthority,
    *,
    quota: ComposerQuotaAdmission,
    session_id: UUID,
    operation_id: str,
    kind: ComposerOperationKind,
    request_hash: str,
    actor_user_id: str,
    request_id: str | None,
    base_state_id: UUID | None,
    request_json: str,
    deadline_seconds: float,
    max_nonterminal: int,
    auth_provider_type: str,
) -> tuple[ComposerOperationRecord, bool]:
    return await run_sync_in_worker(
        authority.admit,
        quota=quota,
        session_id=session_id,
        operation_id=operation_id,
        kind=kind,
        request_hash=request_hash,
        actor_user_id=actor_user_id,
        request_id=request_id,
        base_state_id=base_state_id,
        request_json=request_json,
        deadline_seconds=deadline_seconds,
        max_nonterminal=max_nonterminal,
        auth_provider_type=auth_provider_type,
    )


def start_composer_operation_on_connection(
    conn: Connection, claim: ComposerOperationClaim, *, context: SessionOperationContext, user_message_id: UUID | None
) -> None:
    if context.operation_kind is not SessionOperationKind.COMPOSE or context.fence.session_id != str(claim.session_id):
        raise AuditIntegrityError("composer start context is foreign")
    job = get_composer_operation_for_start_on_connection(conn, claim)
    if (job.kind == "compose_recompose") != (user_message_id is not None):
        raise ValueError("composer start user binding must match the operation kind")
    owner = conn.execute(
        select(fences.c.owner_instance_id)
        .where(
            fences.c.session_id == context.fence.session_id,
            fences.c.operation_id == context.fence.operation_id,
            fences.c.lease_token == context.fence.lease_token,
            fences.c.operation_epoch == context.fence.operation_epoch,
        )
        .limit(1)
    ).scalar_one_or_none()
    if owner is None or job.claim_owner_instance_id != owner:
        raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)
    now = database_now(conn)
    result = conn.execute(
        update(jobs)
        .where(
            *_key(claim.session_id, claim.operation_id),
            jobs.c.status == "queued",
            jobs.c.claim_token == claim.claim_token,
            jobs.c.attempt == claim.attempt,
            jobs.c.claim_owner_instance_id == owner,
            jobs.c.claim_expires_at > now,
            jobs.c.cancel_requested_at.is_(None),
            jobs.c.deadline_at > now,
        )
        .values(
            status="running",
            session_operation_id=context.fence.operation_id,
            session_operation_lease_token=context.fence.lease_token,
            session_operation_epoch=context.fence.operation_epoch,
            started_at=now,
            claim_expires_at=None,
            user_message_id=str(user_message_id) if user_message_id else None,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        row = _read(conn, claim.session_id, claim.operation_id)
        if row is not None and _claim_matches(row, claim) and row.cancel_requested_at is not None:
            raise ComposerOperationCancelledBeforeStart(claim)
        raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)


def _running_predicates(running: ComposerOperationRunning) -> tuple[Any, ...]:
    claim, fence = running.claim, running.session_operation_context.fence
    if running.session_operation_context.operation_kind is not SessionOperationKind.COMPOSE or fence.session_id != str(claim.session_id):
        raise AuditIntegrityError("composer running context is foreign")
    return (
        *_key(claim.session_id, claim.operation_id),
        jobs.c.status == "running",
        jobs.c.claim_token == claim.claim_token,
        jobs.c.attempt == claim.attempt,
        jobs.c.session_operation_id == fence.operation_id,
        jobs.c.session_operation_lease_token == fence.lease_token,
        jobs.c.session_operation_epoch == fence.operation_epoch,
    )


def require_composer_operation_mutation_on_connection(conn: Connection, context: SessionOperationContext) -> None:
    """Positive predicate only for a COMPOSE fence bound to a durable job.

    Ordinary COMPOSE leases (including retained synchronous paths) have no job;
    terminal rows retain their fence identity so this lookup cannot fail open.
    """
    if context.operation_kind is not SessionOperationKind.COMPOSE:
        return
    f = context.fence
    row = conn.execute(
        select(
            jobs.c.status,
            jobs.c.cancel_requested_at,
            jobs.c.deadline_at,
            jobs.c.created_at,
            jobs.c.operation_id,
            jobs.c.attempt,
            jobs.c.claim_token,
            jobs.c.session_operation_id,
            jobs.c.session_operation_lease_token,
        )
        .where(jobs.c.session_id == f.session_id, jobs.c.session_operation_epoch == f.operation_epoch)
        .limit(1)
    ).one_or_none()
    if row is None:
        return
    if row.session_operation_id != f.operation_id or row.session_operation_lease_token != f.lease_token or row.status != "running":
        raise ComposerOperationFenceLost(session_id=UUID(f.session_id), operation_id=row.operation_id, attempt=row.attempt)
    if row.cancel_requested_at is not None:
        raise ComposerOperationCancelledDuringTurn(
            ComposerOperationClaim(
                session_id=UUID(f.session_id), operation_id=row.operation_id, claim_token=row.claim_token, attempt=row.attempt
            )
        )
    now = database_now(conn)
    if restore_utc(row.deadline_at) <= now:
        raise ComposerTurnDeadlineExpired(
            session_id=UUID(f.session_id),
            operation_id=row.operation_id,
            remaining_seconds=(restore_utc(row.deadline_at) - now).total_seconds(),
            budget_seconds_at_running=(restore_utc(row.deadline_at) - restore_utc(row.created_at)).total_seconds(),
        )


def _run_conflict(conn: Connection, session_id: str, now: datetime) -> RuntimeError | None:
    from elspeth.web.coordination.repository import SessionOperationConflictError, run_has_ended

    row = _lease_row(conn, session_id)
    if row is None or row.released_at is not None or row.operation_kind != SessionOperationKind.EXECUTE.value:
        return None
    if restore_utc(row.lease_expires_at) <= now or run_has_ended(conn, row):
        return None
    return SessionOperationConflictError(SessionOperationKind.EXECUTE)


def _lease_row(conn: Connection, session_id: str, *, for_update: bool = False) -> Row[Any] | None:
    """The session's lease row, read as the lease's own statements read it: a damaged stored value is that record's typed damage."""
    # The lease's module imports this one.
    from elspeth.web.coordination.repository import read_lease_row

    return read_lease_row(conn, session_id, for_update=for_update)


def _proposal_composer_binding(
    conn: Connection,
    context: SessionOperationContext,
    *,
    user_message_id: UUID | None,
    actor: str,
    running: ComposerOperationRunning | None,
) -> ComposerOperationBinding | None:
    if context.operation_kind is not SessionOperationKind.COMPOSE:
        if running is not None:
            raise AuditIntegrityError("durable proposal binding requires COMPOSE")
        return None
    fence = context.fence
    row = conn.execute(
        select(jobs)
        .where(
            jobs.c.session_id == fence.session_id,
            jobs.c.session_operation_epoch == fence.operation_epoch,
        )
        .limit(1)
    ).one_or_none()
    if row is None:
        if running is not None:
            raise AuditIntegrityError("durable proposal binding has no job")
        return None
    lease = _lease_row(conn, fence.session_id)
    now = database_now(conn)
    if (
        row.status != "running"
        or row.session_operation_id != fence.operation_id
        or row.session_operation_lease_token != fence.lease_token
        or lease is None
        or lease.operation_id != fence.operation_id
        or lease.lease_token != fence.lease_token
        or lease.operation_epoch != fence.operation_epoch
        or lease.operation_kind != SessionOperationKind.COMPOSE.value
        or lease.released_at is not None
        or restore_utc(lease.lease_expires_at) <= now
        or row.claim_owner_instance_id != lease.owner_instance_id
        or row.claim_token is None
        or row.attempt < 1
    ):
        raise AuditIntegrityError("proposal composer job/fence authority mismatch")
    if running is not None and (
        running.session_operation_context != context
        or running.claim.session_id != UUID(fence.session_id)
        or running.claim.operation_id != row.operation_id
        or running.claim.claim_token != row.claim_token
        or running.claim.attempt != row.attempt
    ):
        raise AuditIntegrityError("proposal composer claim authority mismatch")
    if user_message_id is None or row.user_message_id != str(user_message_id) or actor != f"composer-web:user:{row.actor_user_id}":
        raise AuditIntegrityError("proposal composer actor/user binding mismatch")
    user = conn.execute(
        select(chat_messages_table.c.role, chat_messages_table.c.writer_principal)
        .where(
            chat_messages_table.c.id == str(user_message_id),
            chat_messages_table.c.session_id == fence.session_id,
        )
        .limit(1)
    ).one_or_none()
    if user is None or user.role != "user" or user.writer_principal != "route_user_message":
        raise AuditIntegrityError("proposal composer user is not conversational ingress")
    return ComposerOperationBinding(
        operation_id=row.operation_id,
        session_operation_id=fence.operation_id,
        session_operation_epoch=fence.operation_epoch,
        attempt=row.attempt,
    )


def derive_proposal_composer_binding_on_connection(
    conn: Connection,
    context: SessionOperationContext,
    *,
    user_message_id: UUID | None,
    actor: str,
    running: ComposerOperationRunning | None = None,
) -> ComposerOperationBinding | None:
    require_composer_operation_mutation_on_connection(conn, context)
    return _proposal_composer_binding(conn, context, user_message_id=user_message_id, actor=actor, running=running)


def prove_revocation_composer_binding_on_connection(
    conn: Connection,
    running: ComposerOperationRunning,
    *,
    user_message_id: UUID | None,
    actor: str,
) -> ComposerOperationBinding:
    if type(running) is not ComposerOperationRunning:
        raise TypeError("revocation requires exact running job")
    binding = _proposal_composer_binding(
        conn, running.session_operation_context, user_message_id=user_message_id, actor=actor, running=running
    )
    if binding is None:
        raise AuditIntegrityError("revocation requires durable job binding")
    return binding


def verify_historical_proposal_composer_binding_on_connection(
    conn: Connection,
    *,
    binding: ComposerOperationBinding,
    session_id: UUID,
    user_message_id: UUID | None,
    actor: str | None,
) -> None:
    row = conn.execute(select(jobs).where(*_key(session_id, binding.operation_id)).limit(1)).one_or_none()
    if (
        row is None
        or row.session_operation_id != binding.session_operation_id
        or row.session_operation_epoch != binding.session_operation_epoch
        or row.attempt != binding.attempt
        or user_message_id is None
        or row.user_message_id != str(user_message_id)
        or actor != f"composer-web:user:{row.actor_user_id}"
    ):
        raise AuditIntegrityError("historical proposal operation authority mismatch")


def require_composer_settlement_actor_on_connection(
    conn: Connection,
    running: ComposerOperationRunning,
    *,
    actor: str,
) -> None:
    row = conn.execute(select(jobs.c.actor_user_id).where(*_running_predicates(running)).limit(1)).one_or_none()
    if row is None or actor != f"user:{row.actor_user_id}":
        raise AuditIntegrityError("composer settlement actor does not match running user")


def bind_composer_operation_user_message_on_connection(
    conn: Connection, running: ComposerOperationRunning, *, user_message_id: UUID
) -> None:
    require_composer_operation_mutation_on_connection(conn, running.session_operation_context)
    row = conn.execute(select(jobs.c.kind, jobs.c.user_message_id).where(*_running_predicates(running)).limit(1)).one_or_none()
    if row is None:
        raise ComposerOperationFenceLost(
            session_id=running.claim.session_id, operation_id=running.claim.operation_id, attempt=running.claim.attempt
        )
    if row.kind != "compose_message":
        raise ValueError("only a compose_message operation admits a new user row")
    if row.user_message_id is not None:
        raise AuditIntegrityError("composer user message binding was not fresh")
    result = conn.execute(
        update(jobs)
        .where(
            *_running_predicates(running),
            jobs.c.user_message_id.is_(None),
            jobs.c.kind == "compose_message",
            jobs.c.cancel_requested_at.is_(None),
        )
        .values(user_message_id=str(user_message_id), updated_at=database_now(conn))
    )
    if result.rowcount != 1:
        raise AuditIntegrityError("composer user message binding was not fresh")


def _retire_unpublished_work(conn: Connection, *, session_id: str, failed_fence: str, now: datetime) -> None:
    from elspeth.web.sessions.proposal_authority import reject_unpublished_proposals

    supersede_dead_site_pending_interpretation_events(
        conn, session_id=session_id, build_state_record=None, failed_fence=failed_fence, now=now
    )
    reject_unpublished_proposals(conn, session_id=session_id, failed_fence=failed_fence, now=now)


def settle_composer_operation_on_connection(
    conn: Connection,
    running: ComposerOperationRunning,
    *,
    outcome: MessageWithStateResponse | ComposerOperationError,
    authoritative_failure: bool = False,
    settled_at: datetime | None = None,
) -> ComposerOperationRecord:
    """Sealed terminal CAS. Failed results cannot authorize business mutations."""
    row = _read(conn, running.claim.session_id, running.claim.operation_id)
    if row is not None and row.status in ("completed", "failed"):
        return _record_from_row(row)
    now = database_now(conn)
    if isinstance(outcome, MessageWithStateResponse):
        require_composer_operation_mutation_on_connection(conn, running.session_operation_context)
        if row is not None and restore_utc(row.deadline_at) <= now:
            raise ComposerOperationFenceLost(session_id=running.claim.session_id, operation_id=running.claim.operation_id)
    elif row is not None:
        outcome = _select_failure_on_connection(row, outcome, now=now, authoritative_failure=authoritative_failure)
    if (
        isinstance(outcome, ComposerOperationError)
        and outcome.failure_code == "request_cancelled"
        and row is not None
        and row.cancel_requested_at is None
    ):
        raise AuditIntegrityError("cancel outcome requires a durable Stop marker")
    result = conn.execute(
        update(jobs)
        .where(*_running_predicates(running))
        .values(**_terminal_values(outcome, now=settled_at if settled_at is not None else now, settled_by="owner_terminal"))
    )
    if result.rowcount != 1:
        raise ComposerOperationFenceLost(
            session_id=running.claim.session_id, operation_id=running.claim.operation_id, attempt=running.claim.attempt
        )
    if isinstance(outcome, ComposerOperationError) and outcome.failure_code not in PUBLISHING_ENDS:
        _retire_unpublished_work(
            conn,
            session_id=str(running.claim.session_id),
            failed_fence=running.session_operation_context.fence.operation_id,
            now=now,
        )
    settled = _read(conn, running.claim.session_id, running.claim.operation_id)
    if settled is None:
        raise AuditIntegrityError("owner terminal missing")
    return _record_from_row(settled)
