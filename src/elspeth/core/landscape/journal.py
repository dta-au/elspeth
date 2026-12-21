"""Landscape JSONL change journal for emergency backups.

Multi-worker ordering doctrine (ADR-030 §C.4 row 13, design line 284 / 501)
---------------------------------------------------------------------------
At N=1 the journal is a reliable backup stream. Each transaction persists a
batch in ``sidecar_journal_outbox`` before DBAPI commit. Only a successful
commit makes that batch recoverable; publication fsyncs the JSONL file before
acknowledging the outbox row. The latest receipt anchors bounded recovery
at an exact byte offset. Earlier receipts remain individually resolvable
after their outbox rows are removed. Each batch is bound to a
canonical sidecar owner; drains for that owner are serialized across database
connections and never claim another sidecar's backlog.

At N>1 (leader + followers) each worker writes its own
``db.journal.{worker_hex}.jsonl`` file (derived from the uuid4 hex tail of
its ``worker_id``; see :meth:`LandscapeDB._derive_journal_path`).  Per-worker
files fix the file-corruption half of the shared-file problem but NOT the
ordering half.

**The per-worker journal is FORENSIC-ONLY at N>1.** Records carry
per-statement timestamps (:class:`JournalRecord` key ``"timestamp"``) plus
transaction-local batch identity, but two workers writing to two files still
produce no shared total order.

The **authoritative replay order** is ``run_coordination_events.seq``
(``AUTOINCREMENT`` — design G line 409): every coordination write is fenced
inside a ``BEGIN IMMEDIATE`` transaction and gets an incrementing sequence
number that reflects true WAL commit order across all processes.

Restore tooling **must gate** on single-worker provenance
(``worker_count == 1`` from ``run_workers``) before treating journal records
as an ordered replay log.  A true in-transaction ``journal_seq`` total order
across multiple workers is deferred to a future release.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO, NotRequired, Protocol, TextIO, TypedDict, cast
from uuid import uuid4

import structlog
from sqlalchemy import Update, event, select
from sqlalchemy import exc as sa_exc
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.interfaces import DBAPICursor, ExecutionContext
from sqlalchemy.pool import ConnectionPoolEntry

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.journal_payloads import JOURNAL_CALLS, JournalBinding, JournalHold, PreparedJournalCall, prepare_field
from elspeth.core.landscape.lease_deadlines import install_deadline_guard, rollback_failed_commit
from elspeth.core.landscape.schema import sidecar_journal_outbox_table, sidecar_journal_receipts_table
from elspeth.core.landscape.serialization import serialize_datetime
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_store import FilesystemPayloadStore

logger = structlog.get_logger(__name__)

_BUFFER_STACK_KEY = "landscape_journal_buffer_stack"
_OUTBOX_WRITE_KEY = "landscape_journal_outbox_write"
_PENDING_BATCH_IDS_KEY = "landscape_journal_pending_batch_ids"
_JOURNAL_DIRECTORY_MODE = 0o700
_JOURNAL_FILE_MODE = 0o600
_NON_OWNER_PERMISSION_BITS = stat.S_IRWXG | stat.S_IRWXO
_JOURNAL_OPEN_SECURITY_FLAGS = 0 if os.name == "nt" else os.O_CLOEXEC | os.O_NOFOLLOW
_PAGE_BATCHES = 8
_PAGE_BYTES = 64 * 1024 * 1024
# Text representability backstops only. Read in chunks. These values are
# neither a per-run memory budget nor a journal page size.
_MAX_INLINE_BYTES = {"sqlite": 1_000_000_000, "postgresql": (1 << 30) - 1}


@dataclass(frozen=True, slots=True)
class JournalTicket:
    """Exact destination and transaction identity for a delivery retry."""

    journal_owner: str
    batch_id: str


class JournalStatus(StrEnum):
    DELIVERED = "delivered"
    PENDING = "pending"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class JournalDelivery:
    """Committed tickets captured while the caller owns its arbitration resources."""

    engine: Engine
    tickets: list[JournalTicket] = field(default_factory=list)
    journal: LandscapeJournal | None = None
    sqlite_errors: tuple[type[Exception], ...] = ()


_delivery: ContextVar[JournalDelivery | None] = ContextVar("journal_delivery", default=None)


@contextmanager
def defer_journal_delivery(engine: Engine) -> Iterator[JournalDelivery]:
    """Release locks, the deciding connection and its commit guards before draining."""
    active = _delivery.get()
    if active is not None and active.engine is engine:
        yield active
        return
    delivery = JournalDelivery(engine)
    token = _delivery.set(delivery)
    try:
        yield delivery
    finally:
        _delivery.reset(token)
    if delivery.journal is not None:
        delivery.journal._deliver_committed(delivery.tickets, sqlite_errors=delivery.sqlite_errors)


@dataclass(frozen=True, slots=True)
class _Batch:
    sequence: int
    batch_id: str
    payload: bytes
    count: int


def discard_journal_transaction(conn: Connection) -> None:
    """Discard only owned journal bookkeeping after a known rollback.

    The deadline commit guard also uses this on its explicit DBAPI rollback
    path, where initiating a second SQLAlchemy transaction lifecycle would
    interfere with the commit event currently being dispatched.
    """
    if conn.invalidated:
        return
    if _BUFFER_STACK_KEY in conn.info:
        stack: list[list[JournalRecord]] = conn.info[_BUFFER_STACK_KEY]
        stack.clear()
        stack.append([])
    conn.info.pop(_PENDING_BATCH_IDS_KEY, None)


class _NamedSqlTable(Protocol):
    name: str


class _TableBearingStatement(Protocol):
    table: _NamedSqlTable


class _JournalCompiledContext(Protocol):
    statement: object
    positiontup: Sequence[object] | None
    params: Mapping[str, object]


class PayloadInfo(TypedDict, total=False):
    """Payload enrichment data for calls table inserts."""

    request_ref: str | None
    request_payload: str | None
    response_ref: str | None
    response_payload: str | None
    request_payload_error: str
    response_payload_error: str


class JournalRecord(TypedDict):
    """A journal record capturing a SQL write operation and its parameters."""

    timestamp: str
    statement: str
    parameters: object
    executemany: bool
    # Payload enrichment (when include_payloads is enabled)
    payloads: NotRequired[list[PayloadInfo]]
    request_ref: NotRequired[str | None]
    request_payload: NotRequired[str | None]
    response_ref: NotRequired[str | None]
    response_payload: NotRequired[str | None]
    request_payload_error: NotRequired[str]
    response_payload_error: NotRequired[str]
    _payload_ref_columns: NotRequired[list[str]]
    _payload_id_column: NotRequired[str]
    _payload_bindings: NotRequired[object]
    journal_batch_id: NotRequired[str]
    journal_batch_ordinal: NotRequired[int]
    journal_batch_size: NotRequired[int]


class LandscapeJournal:
    """Append-only JSONL journal of committed database writes.

    Captured statements are inserted into ``sidecar_journal_outbox`` inside
    the transaction being committed. After DBAPI commit succeeds, committed
    batches are fsynced to this file and acknowledged in a new transaction.
    Startup recovery drains any committed-but-unacknowledged batches. This is
    an emergency backup stream, not the canonical audit record.

    At N=1 (single worker) the journal is a reliable ordered stream.
    At N>1 each worker writes its own per-worker file
    (``db.journal.{worker_hex}.jsonl``).  Per-worker files are FORENSIC-ONLY
    because statement timestamps are not cross-process WAL commit order.
    The authoritative replay order is ``run_coordination_events.seq``;
    restore tooling must gate on single-worker provenance.
    See the module docstring for the full multi-worker ordering doctrine.
    """

    def __init__(
        self,
        path: str,
        *,
        fail_on_error: bool,
        include_payloads: bool = False,
        payload_base_path: str | None = None,
    ) -> None:
        self._path = Path(path).resolve(strict=False)
        canonical_path = os.path.normcase(str(self._path))
        self._owner_key = sha256(canonical_path.encode("utf-8")).hexdigest()
        self._owner_lock_key = int.from_bytes(bytes.fromhex(self._owner_key)[:8], byteorder="big", signed=True)
        self._fail_on_error = fail_on_error
        self._include_payloads = include_payloads
        self._payload_owner = object()
        self._payload_store: FilesystemPayloadStore | None = None
        if include_payloads:
            if payload_base_path is None:
                raise ValueError("payload_base_path is required when include_payloads is enabled")
            self._payload_store = FilesystemPayloadStore(Path(payload_base_path))
        self._lock = Lock()
        self._disabled = False
        self._consecutive_failures = 0
        self._total_dropped = 0
        self._engine: Engine | None = None
        self._dialect_do_commit: Callable[[Any], None] | None = None
        self._dialect_name: str | None = None

        self._ensure_owner_only_parent(self._path)

    def prepare_call(
        self,
        *,
        request_ref: str | None,
        response_ref: str | None,
        source: FilesystemPayloadStore | None = None,
        request_bytes: bytes | None = None,
        response_bytes: bytes | None = None,
        hold: JournalHold | None = None,
    ) -> PreparedJournalCall | None:
        """Snapshot exact call refs before entering a writer's fenced transaction."""
        reader = self._payload_store
        if not self._include_payloads or (request_ref is None and response_ref is None):
            return None
        if self._engine is None or reader is None:
            raise RuntimeError("Attach the configured journal before preparing call payloads")
        require_no_active_transaction(self._engine)
        if hold is not None and not isinstance(hold, JournalHold):
            raise TypeError("Expected a journal payload hold")
        if hold is not None and hold.store.db.engine is not self._engine:
            raise AuditIntegrityError("Journal hold belongs to another Landscape")
        same_hold = hold if hold is not None and reader.base_path.samefile(hold.store.binding.root) else None
        same_source = (
            source is not None
            and (request_bytes is not None or response_bytes is not None)
            and (hold is None or same_hold is not None)
            and reader.base_path.samefile(source.base_path)
        )
        limit = _MAX_INLINE_BYTES[self._engine.dialect.name]
        return PreparedJournalCall(
            self._payload_owner,
            prepare_field(reader, request_ref, supplied=request_bytes if same_source else None, hold=same_hold, max_bytes=limit),
            prepare_field(reader, response_ref, supplied=response_bytes if same_source else None, hold=same_hold, max_bytes=limit),
        )

    def attach(self, engine: Engine) -> None:
        """Attach journal listeners to a SQLAlchemy engine.

        The engine's schema must already define ``sidecar_journal_outbox`` and
        ``sidecar_journal_receipts`` before any captured write commits.
        ``LandscapeDB`` provisions both tables through its ordinary schema
        lifecycle. Direct test/tool callers must provision the same metadata
        explicitly. ``attach`` never creates schema on an arbitrary engine.

        Listens to savepoint events in addition to commit/rollback so that
        writes inside rolled-back savepoints are discarded from the buffer
        rather than included in the outer transaction's outbox batch.
        """
        if self._engine is not None:
            raise RuntimeError("LandscapeJournal is already attached to an engine")
        self._engine = engine
        self._dialect_name = engine.dialect.name
        original_do_commit = engine.dialect.do_commit
        self._dialect_do_commit = original_do_commit

        def committed_do_commit(dbapi_connection: Any) -> None:
            pending = dbapi_connection.info.pop(_PENDING_BATCH_IDS_KEY, ())
            sqlite_errors: tuple[type[Exception], ...] = ()
            try:
                if pending:
                    # SQLCipher uses the pysqlite dialect but raises its own DBAPI
                    # errors. Keep the classes, never the connection, for deferred delivery.
                    if self._dialect_name == "sqlite":
                        raw = dbapi_connection.driver_connection
                        sqlite_errors = (raw.OperationalError, raw.InterfaceError)
                    with closing(dbapi_connection.cursor()) as cursor:
                        self._require_durable_commit(dbapi_connection, cursor)
                original_do_commit(dbapi_connection)
            except BaseException:
                if pending:
                    self._rollback_driver(dbapi_connection)
                raise
            if not pending:
                return
            tickets = tuple(JournalTicket(self._owner_key, batch_id) for batch_id in pending)
            delivery = _delivery.get()
            if delivery is not None and delivery.engine is engine:
                delivery.journal = self
                delivery.sqlite_errors = sqlite_errors
                delivery.tickets.extend(tickets)
                return
            self._deliver_committed(tickets, dbapi_connection, sqlite_errors=sqlite_errors)

        engine.dialect.do_commit = committed_do_commit  # type: ignore[method-assign]
        event.listen(engine, "after_cursor_execute", self._after_cursor_execute)
        event.listen(engine, "commit", self._before_commit)
        event.listen(engine, "rollback", self._after_rollback)
        event.listen(engine, "savepoint", self._after_savepoint)
        event.listen(engine, "rollback_savepoint", self._after_rollback_savepoint)
        event.listen(engine, "release_savepoint", self._after_release_savepoint)
        event.listen(engine, "checkin", self._after_checkin)
        install_deadline_guard(engine, after_journal=True)

    @staticmethod
    def _after_checkin(dbapi_connection: object, record: ConnectionPoolEntry) -> None:
        """A late commit listener can fail without a Connection rollback event."""
        record.info.pop(_BUFFER_STACK_KEY, None)
        record.info.pop(_OUTBOX_WRITE_KEY, None)
        record.info.pop(_PENDING_BATCH_IDS_KEY, None)

    def _ensure_buffer_stack(self, conn: Connection) -> list[list[JournalRecord]]:
        """Return the buffer stack for a connection, creating if needed.

        The stack always has at least one buffer (the root). Savepoint
        events push/pop additional buffers on top.
        """
        if _BUFFER_STACK_KEY not in conn.info:
            conn.info[_BUFFER_STACK_KEY] = [[]]
        stack: list[list[JournalRecord]] = conn.info[_BUFFER_STACK_KEY]
        return stack

    def _after_cursor_execute(
        self,
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        if _OUTBOX_WRITE_KEY in conn.info and conn.info[_OUTBOX_WRITE_KEY] is True:
            return
        if not self._is_write_statement(statement):
            return

        record: JournalRecord = {
            "timestamp": now().isoformat(),
            "statement": statement,
            "parameters": self._normalize_parameters(parameters),
            "executemany": executemany,
        }
        if self._include_payloads:
            payload_ref_columns = self._payload_ref_columns_from_context(context, parameters)
            if payload_ref_columns is not None:
                record["_payload_ref_columns"] = payload_ref_columns
                compiled = context.compiled
                record["_payload_id_column"] = (
                    "journal_call_id" if compiled is not None and isinstance(compiled.statement, Update) else "call_id"
                )
                if JOURNAL_CALLS in context.execution_options:
                    record["_payload_bindings"] = context.execution_options[JOURNAL_CALLS]

        stack = self._ensure_buffer_stack(conn)
        stack[-1].append(record)

    def _after_savepoint(self, conn: Connection, name: str) -> None:
        """Push a new buffer for the savepoint's scope."""
        stack = self._ensure_buffer_stack(conn)
        stack.append([])

    def _after_rollback_savepoint(self, conn: Connection, name: str, context: None) -> None:
        """Discard writes from the rolled-back savepoint."""
        stack = self._ensure_buffer_stack(conn)
        if len(stack) > 1:
            stack.pop()

    def _after_release_savepoint(self, conn: Connection, name: str, context: None) -> None:
        """Merge committed savepoint writes into the parent buffer."""
        stack = self._ensure_buffer_stack(conn)
        if len(stack) > 1:
            released = stack.pop()
            stack[-1].extend(released)

    def _take_buffered_records(self, conn: Connection) -> list[JournalRecord]:
        if _BUFFER_STACK_KEY not in conn.info:
            return []

        stack: list[list[JournalRecord]] = conn.info[_BUFFER_STACK_KEY]
        all_records: list[JournalRecord] = []
        for buffer in stack:
            all_records.extend(buffer)
        stack.clear()
        stack.append([])
        return all_records

    def _before_commit(self, conn: Connection) -> None:
        """Persist one journal batch inside the transaction being committed."""
        try:
            self._prepare_commit(conn)
        except BaseException:
            rollback_failed_commit(conn)
            raise

    def _prepare_commit(self, conn: Connection) -> None:
        """Serialize the journal batch before the deadline guard observes time."""
        all_records = self._take_buffered_records(conn)
        if not all_records:
            return
        if self._include_payloads:
            self._enrich_committed_records(all_records)

        batch_id = uuid4().hex
        batch_size = len(all_records)
        for ordinal, record in enumerate(all_records):
            record["journal_batch_id"] = batch_id
            record["journal_batch_ordinal"] = ordinal
            record["journal_batch_size"] = batch_size
        records_json = "[" + ",".join(self._serialize_record(record) for record in all_records) + "]"

        conn.info[_OUTBOX_WRITE_KEY] = True
        try:
            if conn.dialect.name == "postgresql":
                # PostgreSQL sequences are allocated before commit. Serialize
                # producers before allocation so a later batch never overtakes
                # an invisible earlier one. Two-int keys are disjoint from the
                # single-bigint lock held by the destination drainer.
                key = bytes.fromhex(self._owner_key)
                conn.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(%s, %s)",
                    (int.from_bytes(key[:4], signed=True), int.from_bytes(key[4:8], signed=True)),
                )
            conn.execute(
                sidecar_journal_outbox_table.insert().values(
                    batch_id=batch_id,
                    journal_owner=self._owner_key,
                    created_at=now(),
                    records_json=records_json,
                )
            )
        finally:
            if _OUTBOX_WRITE_KEY in conn.info:
                conn.info.pop(_OUTBOX_WRITE_KEY)
        if _PENDING_BATCH_IDS_KEY not in conn.info:
            conn.info[_PENDING_BATCH_IDS_KEY] = []
        pending: list[str] = conn.info[_PENDING_BATCH_IDS_KEY]
        pending.append(batch_id)

    def _enrich_committed_records(self, records: list[JournalRecord]) -> None:
        for record in records:
            self._enrich_with_payloads(record)
            record.pop("_payload_ref_columns", None)
            record.pop("_payload_id_column", None)
            record.pop("_payload_bindings", None)

    def _after_rollback(self, conn: Connection) -> None:
        discard_journal_transaction(conn)

    # After this many consecutive failures, disable until next success
    _MAX_CONSECUTIVE_FAILURES = 5

    def _deliver_committed(
        self, tickets: Sequence[JournalTicket], connection: Any = None, *, sqlite_errors: tuple[type[Exception], ...]
    ) -> None:
        """An operational drain failure must never prompt replay of committed work."""
        if self._engine is None or self._dialect_do_commit is None:
            raise RuntimeError("LandscapeJournal must be attached before delivery")
        driver = self._engine.dialect.loaded_dbapi
        delivery_errors: tuple[type[Exception], ...] = (
            *sqlite_errors,
            driver.OperationalError,
            driver.InterfaceError,
            sa_exc.OperationalError,
            sa_exc.InterfaceError,
            sa_exc.TimeoutError,
        )
        try:
            if connection is None:
                self.drain_page()
            else:
                self._drain_committed_outbox(connection, self._dialect_do_commit)
        except delivery_errors as exc:
            logger.error(
                "journal_outbox_delivery_unknown",
                owner=self._owner_key,
                batches=[ticket.batch_id for ticket in tickets],
                status=JournalStatus.UNKNOWN.value,
                error_type=type(exc).__name__,
            )

    def recover_pending(self, engine: Engine) -> None:
        """Recover every committed page on startup, releasing ownership between pages."""
        if engine is not self._engine:
            raise RuntimeError("LandscapeJournal must be attached to this engine before recovery")
        while self.drain_page(raise_on_publish_error=self._fail_on_error):
            pass

    def drain_page(self, *, raise_on_publish_error: bool = False) -> tuple[JournalTicket, ...]:
        """Publish at most one page after returning the caller's connection."""
        if self._engine is None or self._dialect_do_commit is None:
            raise RuntimeError("LandscapeJournal must be attached before recovery")
        require_no_active_transaction(self._engine)
        dbapi_connection = self._engine.raw_connection()
        try:
            return self._drain_committed_outbox(dbapi_connection, self._dialect_do_commit, raise_on_publish_error=raise_on_publish_error)
        finally:
            dbapi_connection.close()

    def resolve(self, ticket: JournalTicket) -> JournalStatus:
        """Resolve a committed batch in one fresh snapshot, including after a lost ACK."""
        if self._engine is None or ticket.journal_owner != self._owner_key:
            raise ValueError("Journal ticket does not belong to this destination")
        require_no_active_transaction(self._engine)
        outbox = sidecar_journal_outbox_table.c
        receipts = sidecar_journal_receipts_table.c
        with self._engine.connect() as conn:
            if self._dialect_name == "postgresql":
                conn.begin()
                with closing(conn.connection.cursor()) as cursor:
                    self._require_route(conn.connection, cursor)
            pending, acknowledged = conn.execute(
                select(
                    select(outbox.sequence)
                    .where(outbox.journal_owner == self._owner_key, outbox.batch_id == ticket.batch_id)
                    .scalar_subquery(),
                    select(receipts.sequence)
                    .where(receipts.journal_owner == self._owner_key, receipts.batch_id == ticket.batch_id)
                    .scalar_subquery(),
                )
            ).one()
        if acknowledged is not None:
            if pending is not None:
                raise AuditIntegrityError("Landscape journal batch is both pending and acknowledged")
            return JournalStatus.DELIVERED
        return JournalStatus.PENDING if pending is not None else JournalStatus.UNKNOWN

    @staticmethod
    def _rollback_driver(connection: Any) -> None:
        try:
            connection.rollback()
        except BaseException as error:
            connection.invalidate(error)
            raise

    def _require_route(self, connection: Any, cursor: DBAPICursor) -> None:
        from elspeth.core.payload_ledger.durability import PayloadDurabilityError

        if self._dialect_name == "sqlite":
            cursor.execute("PRAGMA synchronous")
            row = cursor.fetchone()
            if connection.driver_connection.in_transaction is not True or row is None or type(row[0]) is not int or row[0] != 2:
                raise PayloadDurabilityError("Journal delivery requires a SQLite FULL transaction")
        elif self._dialect_name == "postgresql":
            from elspeth.core.payload_ledger.durability import require_postgres_cursor

            if connection.driver_connection.autocommit is not False:
                raise PayloadDurabilityError("Journal delivery requires a PostgreSQL transaction")
            require_postgres_cursor(cursor)
        else:
            raise RuntimeError(f"Unsupported journal outbox dialect: {self._dialect_name!r}")

    def _require_durable_commit(self, connection: Any, cursor: DBAPICursor) -> None:
        self._require_route(connection, cursor)
        if self._dialect_name == "postgresql":
            cursor.execute("SET LOCAL statement_timeout = '0ms'")

    def _read_page(self, cursor: DBAPICursor, last_sequence: int) -> tuple[_Batch, ...]:
        # records_json is ASCII (json.dumps with ensure_ascii=True). Fetch
        # only a bounded size index before selecting the actual text. An
        # indivisible oversized transaction occupies one page by itself.
        placeholder = "?" if self._dialect_name == "sqlite" else "%s"
        cursor.execute(
            f"SELECT o.sequence, o.batch_id, length(o.records_json), r.sequence FROM sidecar_journal_outbox o "
            f"LEFT JOIN sidecar_journal_receipts r ON r.journal_owner = o.journal_owner AND r.batch_id = o.batch_id "
            f"WHERE o.journal_owner = {placeholder} ORDER BY o.sequence LIMIT {placeholder}",
            (self._owner_key, _PAGE_BATCHES),
        )
        budget = _PAGE_BYTES
        batches: list[_Batch] = []
        for sequence, batch_id, length, duplicate in cursor.fetchall():
            if duplicate is not None or sequence <= last_sequence:
                raise AuditIntegrityError("Landscape journal outbox overlaps acknowledged delivery")
            if batches and length > budget:
                break
            cursor.execute(
                f"SELECT records_json FROM sidecar_journal_outbox WHERE sequence = {placeholder} "
                f"AND batch_id = {placeholder} AND journal_owner = {placeholder}",
                (sequence, batch_id, self._owner_key),
            )
            row = cursor.fetchone()
            if row is None:
                raise AuditIntegrityError("Landscape journal outbox changed during delivery")
            records = self._deserialize_outbox_records(batch_id, row[0])
            payload = b"".join((self._serialize_record(record) + "\n").encode("utf-8") for record in records)
            batches.append(_Batch(sequence, batch_id, payload, len(records)))
            budget -= length
        return tuple(batches)

    def _drain_committed_outbox(
        self,
        dbapi_connection: Any,
        do_commit: Callable[[Any], None],
        *,
        raise_on_publish_error: bool = False,
    ) -> tuple[JournalTicket, ...]:
        cursor = dbapi_connection.cursor()
        try:
            if self._dialect_name == "sqlite":
                cursor.execute("BEGIN IMMEDIATE")
                placeholder = "?"
            elif self._dialect_name == "postgresql":
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", (self._owner_lock_key,))
                placeholder = "%s"
            else:
                raise RuntimeError(f"Unsupported journal outbox dialect: {self._dialect_name!r}")
            self._require_route(dbapi_connection, cursor)
            cursor.execute(
                f"SELECT sequence, start_offset, end_offset, payload_sha256 FROM sidecar_journal_receipts "
                f"WHERE journal_owner = {placeholder} ORDER BY sequence DESC LIMIT 1",
                (self._owner_key,),
            )
            checkpoint = cursor.fetchone()
            page = self._read_page(cursor, checkpoint[0] if checkpoint is not None else 0)
            try:
                offset = self._publish_page(checkpoint, page)
            except OSError:
                if raise_on_publish_error:
                    raise
                offset = None
            if offset is None:
                logger.error(
                    "journal_outbox_publish_deferred",
                    owner=self._owner_key,
                    batches=[batch.batch_id for batch in page],
                    status=JournalStatus.PENDING.value,
                )
            if offset is None or not page:
                dbapi_connection.rollback()
                return ()

            for batch in page:
                sequence, batch_id = batch.sequence, batch.batch_id
                start_offset, end_offset = offset, offset + len(batch.payload)
                payload_sha256 = sha256(batch.payload).hexdigest()
                cursor.execute(
                    f"INSERT INTO sidecar_journal_receipts (journal_owner, sequence, batch_id, start_offset, end_offset, "
                    f"payload_sha256) VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})",
                    (self._owner_key, sequence, batch_id, start_offset, end_offset, payload_sha256),
                )
                if cursor.rowcount != 1:
                    raise AuditIntegrityError("Landscape journal receipt was not created")
                cursor.execute(
                    f"DELETE FROM sidecar_journal_outbox WHERE sequence = {placeholder} AND journal_owner = {placeholder}",
                    (sequence, self._owner_key),
                )
                if cursor.rowcount != 1:
                    raise AuditIntegrityError(f"sidecar journal outbox batch sequence {sequence} lost drain ownership")
                offset = end_offset
            self._require_durable_commit(dbapi_connection, cursor)
            try:
                do_commit(dbapi_connection)
            except OSError as exc:
                if raise_on_publish_error:
                    raise
                self._rollback_driver(dbapi_connection)
                logger.error(
                    "journal_outbox_ack_unknown",
                    owner=self._owner_key,
                    batches=[batch.batch_id for batch in page],
                    status=JournalStatus.UNKNOWN.value,
                    error_type=type(exc).__name__,
                )
                return ()
            return tuple(JournalTicket(self._owner_key, batch.batch_id) for batch in page)
        except BaseException:
            self._rollback_driver(dbapi_connection)
            raise
        finally:
            cursor.close()

    @staticmethod
    def _deserialize_outbox_records(batch_id: str, records_json: str) -> list[JournalRecord]:
        try:
            raw_records = json.loads(records_json)
        except json.JSONDecodeError as exc:
            raise AuditIntegrityError(f"sidecar journal outbox batch {batch_id!r} is corrupt") from exc
        if type(raw_records) is not list or not raw_records:
            raise AuditIntegrityError(f"sidecar journal outbox batch {batch_id!r} has invalid records")
        records: list[JournalRecord] = []
        expected_size = len(raw_records)
        for ordinal, raw_record in enumerate(raw_records):
            if type(raw_record) is not dict:
                raise AuditIntegrityError(f"sidecar journal outbox batch {batch_id!r} has an invalid record")
            required_metadata = {"journal_batch_id", "journal_batch_ordinal", "journal_batch_size"}
            if not required_metadata <= set(raw_record):
                raise AuditIntegrityError(f"sidecar journal outbox batch {batch_id!r} metadata is inconsistent")
            if (
                type(raw_record["journal_batch_ordinal"]) is not int
                or type(raw_record["journal_batch_size"]) is not int
                or raw_record["journal_batch_id"] != batch_id
                or raw_record["journal_batch_ordinal"] != ordinal
                or raw_record["journal_batch_size"] != expected_size
            ):
                raise AuditIntegrityError(f"sidecar journal outbox batch {batch_id!r} metadata is inconsistent")
            records.append(cast(JournalRecord, raw_record))
        return records

    def _publish_page(self, checkpoint: Sequence[Any] | None, page: tuple[_Batch, ...]) -> int | None:
        """Verify the last ACK and recognize only an exact pending prefix at EOF."""
        with self._lock:
            start = 0
            matched = 0
            try:
                handle = self._open_owner_only_read_write()
            except FileNotFoundError as exc:
                if checkpoint is not None:
                    raise AuditIntegrityError("Landscape journal checkpoint file is missing") from exc
            else:
                with handle:
                    if checkpoint is not None:
                        _, previous, start, digest = checkpoint
                        if previous < 0 or start <= previous:
                            raise AuditIntegrityError("Landscape journal checkpoint offsets are inconsistent")
                        handle.seek(previous)
                        remaining = start - previous
                        observed = sha256()
                        while remaining:
                            block = handle.read(min(remaining, 65536))
                            if not block:
                                raise AuditIntegrityError("Landscape journal is shorter than its durable checkpoint")
                            observed.update(block)
                            remaining -= len(block)
                        if observed.hexdigest() != digest:
                            raise AuditIntegrityError("Landscape journal differs from its durable checkpoint")
                    elif page:
                        # Blank leading lines are permitted by the JSONL reader.
                        # Bound this check even if the destination is unrelated.
                        prefix = handle.read(4096)
                        start = len(prefix) - len(prefix.lstrip(b"\r\n"))
                        handle.seek(start)
                    for batch in page:
                        current = handle.read(len(batch.payload))
                        if not batch.payload.startswith(current):
                            raise AuditIntegrityError("Landscape journal contains corrupt JSON or changed pending evidence")
                        matched += len(current)
                        if len(current) < len(batch.payload):
                            break
                    if handle.read(1):
                        raise AuditIntegrityError("Landscape journal contains unrecognized data after pending batches")

            if not page:
                return start
            # An earlier append can have succeeded without either sync or
            # ACK. Even an empty suffix must repeat both durability barriers.
            suffix = b"".join(batch.payload for batch in page)[matched:]
            if not self._append_payload_locked(suffix.decode("utf-8"), sum(batch.count for batch in page)):
                return None
            with self._open_owner_only_read_write() as published:
                published.seek(start)
                for batch in page:
                    if published.read(len(batch.payload)) != batch.payload:
                        raise AuditIntegrityError("Landscape journal appended bytes differ from the committed batch")
                if published.read(1):
                    raise AuditIntegrityError("Landscape journal grew unexpectedly during append")
            return start

    def _append_records(self, records: list[JournalRecord]) -> bool:
        payload = "\n".join(self._serialize_record(record) for record in records) + "\n"
        with self._lock:
            return self._append_payload_locked(payload, len(records))

    def _append_payload_locked(self, payload: str, record_count: int) -> bool:
        """Append one prepared payload while ``self._lock`` is held."""
        if self._disabled:
            self._total_dropped += record_count
            attempt_recovery = self._total_dropped % 100 == 0
            logger.warning(
                "journal_recovery_attempt" if attempt_recovery else "journal_records_dropped",
                event_type="journal_records_dropped",
                consecutive_failures=self._consecutive_failures,
                total_dropped=self._total_dropped,
                batch_size=record_count,
            )
            if attempt_recovery:
                self._disabled = False
            else:
                return False

        try:
            with self._open_owner_only_append() as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            self._fsync_parent_directory()
            if self._consecutive_failures > 0:
                logger.info(
                    "journal_recovered",
                    consecutive_failures=self._consecutive_failures,
                    total_dropped=self._total_dropped,
                )
            self._consecutive_failures = 0
            return True
        except OSError as exc:
            self._consecutive_failures += 1
            self._total_dropped += record_count
            logger.error(
                "journal_write_failed",
                event_type="journal_records_dropped",
                consecutive_failures=self._consecutive_failures,
                max_failures=self._MAX_CONSECUTIVE_FAILURES,
                records_dropped=record_count,
                total_dropped=self._total_dropped,
                error=str(exc),
            )
            if self._fail_on_error:
                raise
            if self._consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
                logger.error(
                    "journal_disabled",
                    event_type="journal_records_dropped",
                    consecutive_failures=self._consecutive_failures,
                    total_dropped=self._total_dropped,
                )
                self._disabled = True
            return False

    def _fsync_parent_directory(self) -> None:
        """Durably publish a newly-created journal directory entry on POSIX."""
        if os.name == "nt":
            return
        directory_fd = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _ensure_owner_only_parent(path: Path) -> None:
        if os.name == "nt":
            path.parent.mkdir(parents=True, exist_ok=True)
            return

        missing: list[Path] = []
        current = path.parent
        while not current.exists():
            missing.append(current)
            parent = current.parent
            if parent == current:
                break
            current = parent

        for directory in reversed(missing):
            try:
                directory.mkdir(mode=_JOURNAL_DIRECTORY_MODE)
            except FileExistsError:
                # Created concurrently between the exists() probe and mkdir.
                # Fall through: the owner-only invariant is verified below on
                # the create and race paths alike — a race-created ancestor
                # with lax permissions would let another user unlink/rename
                # the open journal file.
                pass
            else:
                directory.chmod(_JOURNAL_DIRECTORY_MODE)
            LandscapeJournal._verify_owner_only_dir(directory)

    def _open_owner_only_append(self) -> TextIO:
        return open(self._path, "a", encoding="utf-8", newline="", opener=self._open_verified_descriptor)

    def _open_owner_only_read(self) -> TextIO:
        return open(self._path, encoding="utf-8", opener=self._open_verified_descriptor)

    def _open_owner_only_read_write(self) -> BinaryIO:
        return open(self._path, "r+b", opener=self._open_verified_descriptor)

    def _open_verified_descriptor(self, path: str, flags: int) -> int:
        # open validates its arguments before calling the opener. Its FileIO
        # owns the returned descriptor, including during wrapper construction.
        try:
            fd = os.open(path, flags | _JOURNAL_OPEN_SECURITY_FLAGS, _JOURNAL_FILE_MODE)
        except IsADirectoryError as exc:
            if not flags & os.O_RDWR:
                raise
            raise OSError("Landscape journal path must be a regular file") from exc
        try:
            self._verify_owner_only_file(fd)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def _verify_owner_only_file(fd: int) -> None:
        if os.name == "nt":
            return

        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Landscape journal path must be a regular file")
        if info.st_uid != os.getuid():
            raise PermissionError("Landscape journal file must be owned by the current user")
        if mode & _NON_OWNER_PERMISSION_BITS:
            raise PermissionError("Landscape journal file must be owner-only before appending")

    @staticmethod
    def _verify_owner_only_dir(directory: Path) -> None:
        if os.name == "nt":
            return

        # lstat, not stat: a symlink planted at an ancestor position in the
        # mkdir race window must be rejected outright, never followed.
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("Landscape journal parent must be a directory")
        if info.st_uid != os.getuid():
            raise PermissionError("Landscape journal parent directory must be owned by the current user")
        if stat.S_IMODE(info.st_mode) & _NON_OWNER_PERMISSION_BITS:
            raise PermissionError("Landscape journal parent directory must be owner-only")

    @staticmethod
    def _serialize_record(record: JournalRecord) -> str:
        public_record = {key: value for key, value in record.items() if not key.startswith("_")}
        safe = serialize_datetime(public_record)
        try:
            return json.dumps(safe, allow_nan=False)
        except TypeError as exc:
            raise AuditIntegrityError(
                f"Journal record failed to serialize — non-JSON-serializable type in "
                f"SQL parameters (Tier 1 violation). Statement: "
                f"{record['statement']!r}. Error: {exc}"
            ) from exc

    @staticmethod
    @trust_boundary(
        tier=3,
        source=(
            "the parameters value SQLAlchemy passes to the after_cursor_execute listener — a "
            "third-party-shaped tuple/list/dict container ELSPETH does not construct"
        ),
        source_param="parameters",
        suppresses=("R5",),
        invariant=(
            "normalizes recognized tuple/list/dict shapes recursively and raises AuditIntegrityError "
            "(via serialize_datetime) for non-finite float values that may not enter audit data"
        ),
        test_ref="tests/unit/core/landscape/test_journal.py::TestNormalizeParameters::test_non_finite_float_parameter_raises",
        test_fingerprint="f3f190a037435940629b286ee64f5b277e4fec4d6017be4c50c139e552cf4c54",
    )
    def _normalize_parameters(parameters: Any) -> Any:
        if isinstance(parameters, list):
            return [LandscapeJournal._normalize_parameters(item) for item in parameters]
        if isinstance(parameters, tuple):
            return [LandscapeJournal._normalize_parameters(item) for item in parameters]
        if isinstance(parameters, dict):
            return {key: LandscapeJournal._normalize_parameters(value) for key, value in parameters.items()}
        return serialize_datetime(parameters)

    @staticmethod
    def _is_write_statement(statement: str) -> bool:
        sql = statement.lstrip().upper()
        return sql.startswith("INSERT") or sql.startswith("UPDATE") or sql.startswith("DELETE") or sql.startswith("REPLACE")

    def _payload_ref_columns_from_context(self, context: ExecutionContext, parameters: Any) -> list[str] | None:
        try:
            compiled = cast("_JournalCompiledContext | None", context.compiled)
        except AttributeError as exc:
            raise AuditIntegrityError("Landscape journal SQLAlchemy execution context is missing compiled metadata") from exc
        if compiled is None:
            return None
        statement = compiled.statement
        try:
            table = cast("_TableBearingStatement", statement).table
        except AttributeError:
            return None
        if table.name != "calls":
            return None
        positiontup = compiled.positiontup
        if positiontup:
            return [str(column) for column in positiontup]
        if isinstance(parameters, Mapping):
            return [str(column) for column in parameters]
        return [str(column) for column in compiled.params]

    def _enrich_with_payloads(self, record: JournalRecord) -> None:
        """Validate surviving statement bindings and resolve only their prepared data."""
        if "_payload_ref_columns" not in record:
            return
        columns = record["_payload_ref_columns"]
        if "request_ref" not in columns and "response_ref" not in columns:
            if "_payload_bindings" in record:
                raise AuditIntegrityError("Prepared journal call has no matching payload columns")
            return
        rows = cast("list[object]", record["parameters"]) if record["executemany"] else [record["parameters"]]
        bindings: tuple[JournalBinding | None, ...]
        if "_payload_bindings" in record:
            raw = record["_payload_bindings"]
            if type(raw) is not tuple or len(raw) != len(rows) or not all(isinstance(item, JournalBinding) for item in raw):
                raise AuditIntegrityError("Prepared journal calls do not match the statement rows")
            bindings = raw
        else:
            bindings = (None,) * len(rows)
        enrichments = [
            self._payloads_for_values(self._columns_to_values(columns, params), record["_payload_id_column"], binding)
            for params, binding in zip(rows, bindings, strict=True)
        ]
        if record["executemany"]:
            record["payloads"] = enrichments
        else:
            (payload_dict,) = enrichments
            if "request_ref" in payload_dict:
                record["request_ref"] = payload_dict["request_ref"]
            if "request_payload" in payload_dict:
                record["request_payload"] = payload_dict["request_payload"]
            if "request_payload_error" in payload_dict:
                record["request_payload_error"] = payload_dict["request_payload_error"]
            if "response_ref" in payload_dict:
                record["response_ref"] = payload_dict["response_ref"]
            if "response_payload" in payload_dict:
                record["response_payload"] = payload_dict["response_payload"]
            if "response_payload_error" in payload_dict:
                record["response_payload_error"] = payload_dict["response_payload_error"]

    def _payloads_for_values(self, values: Mapping[str, object], id_column: str, binding: JournalBinding | None) -> PayloadInfo:
        request = response = None
        if binding is not None:
            if (
                binding.prepared.owner is not self._payload_owner
                or id_column not in values
                or type(values[id_column]) is not str
                or values[id_column] != binding.call_id
            ):
                raise AuditIntegrityError("Prepared journal evidence does not match the final call ID or destination")
            request, response = binding.prepared.request, binding.prepared.response
        for column, prepared in (("request_ref", request), ("response_ref", response)):
            actual = values[column] if column in values else None
            if prepared is None:
                if actual is not None:
                    raise AuditIntegrityError(f"Missing prepared journal evidence for {column}")
            elif type(actual) is not str or prepared.ref != actual:
                raise AuditIntegrityError(f"Prepared journal evidence differs from the committed {column}")

        result: PayloadInfo = {}
        if "request_ref" in values:
            result["request_ref"] = request.ref if request is not None else None
            payload, error = request.resolve(strict=self._fail_on_error) if request is not None else (None, None)
            result["request_payload"] = payload
            if error is not None:
                result["request_payload_error"] = error
        if "response_ref" in values:
            result["response_ref"] = response.ref if response is not None else None
            payload, error = response.resolve(strict=self._fail_on_error) if response is not None else (None, None)
            result["response_payload"] = payload
            if error is not None:
                result["response_payload_error"] = error
        return result

    @staticmethod
    def _columns_to_values(columns: list[str], params: Any) -> dict[str, object]:
        if isinstance(params, dict):
            return {col: params[col] for col in columns}
        return dict(zip(columns, params, strict=True))
