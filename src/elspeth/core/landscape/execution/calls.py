"""External call audit persistence (split from ``ExecutionRepository``).

Owns every write and read of the ``calls`` table — both node-state-parented
and operation-parented calls — plus thread-safe call index allocation
(one Lock + per-state and per-operation dicts), database-owned collision
recovery across independent recorders, and payload staging / post-insert
materialization into the payload store.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Collection, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, Literal, NamedTuple, cast

import structlog
from sqlalchemy import Exists, and_, bindparam, exists, func, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts import Call, CallStatus, CallType, FrameworkBugError
from elspeth.contracts.audit import CallVerification, validate_approved_prompt_artifact_hash, validate_call_admission_outcome
from elspeth.contracts.call_data import CallPayload, LLMCallResponse
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect, NodeType, RunMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.freeze import require_int
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadLedgerError, PayloadRunMode
from elspeth.contracts.payload_store import EphemeralPayloadStore, PayloadNotFoundError
from elspeth.contracts.payload_store import IntegrityError as PayloadIntegrityError
from elspeth.contracts.row_data import CallDataResult, CallDataState
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.ids import generate_id
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_identity import MAX_LINEAGE_DEPTH, MAX_LINEAGE_NODES_PER_MEMBER, MAX_LINEAGE_PARENTS
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.journal_payloads import PreparedJournalCall
from elspeth.core.landscape.model_loaders import CallLoader
from elspeth.core.landscape.reproducibility import (
    _validate_node_determinism_values,
)
from elspeth.core.landscape.run_coordination_repository import (
    RefusedCallRecord,
    RefusedCallWorkItem,
    fenced_leader_transaction,
    record_refused_call,
)
from elspeth.core.landscape.schema import (
    call_verifications_table,
    calls_table,
    node_states_table,
    nodes_table,
    operations_table,
    rows_table,
    runs_table,
    token_lineage_frames_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.landscape.verification_reads import (
    get_verification_decision,
    get_verification_decisions_for_calls,
    get_verification_decisions_for_run,
    iter_verification_decisions_for_run,
)
from elspeth.core.payload_ledger.files import MissingPayloadError, PayloadUnavailableError
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.member import for_claim
from elspeth.core.payload_ledger.row_references import Uses, require_direct_on, require_sites_on, settle_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import site_prefix, site_uses

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.pdf_render import PDFRenderReceiptData
    from elspeth.core.landscape.database import LandscapeDB


logger = structlog.get_logger(__name__)


class _CallPages(NamedTuple):
    """Typed page roles belong to the response, even when it is attached later."""

    call_id: str
    manifest: DependencyManifest


class _StateCall(NamedTuple):
    state_id: str
    call_id: str
    member_token: WorkerMembershipToken
    work_item: TokenWorkItem


class _PreparedCallData(NamedTuple):
    """Intermediate result from _prepare_call_payloads.

    Carries stable hashes plus any payload bytes that still need post-insert
    materialization into the payload store.
    """

    request_hash: str
    request_ref: str | None
    response_hash: str | None
    response_ref: str | None
    error_json: str | None
    request_bytes: bytes | None
    response_bytes: bytes | None
    store: RunPayloadStore | None
    pages: _CallPages | None
    local: bool = False


class _CallPublication(NamedTuple):
    """Exact fields introduced by one INSERT or subsequent materialization."""

    store: RunPayloadStore
    supplied: Uses
    request_ref: str | None
    response_ref: str | None
    pages: _CallPages | None

    def publish_on(self, conn: Connection, *, call_id: str, prior: tuple[str | None, str | None] | None = None) -> None:
        prefix = site_prefix(run_id=self.store.run_id, table="calls", durable_key=call_id)
        if self.pages is not None and self.pages.call_id != call_id:
            raise AuditIntegrityError("PDF page declaration does not match the final call")

        def uses(request: str | None, response: str | None) -> Uses:
            fields = tuple((name, ref) for name, ref in (("request_ref", request), ("response_ref", response)) if ref is not None)
            manifest = self.pages.manifest if self.pages is not None and response is not None else DependencyManifest()
            return site_uses(
                namespace=self.store.binding.namespace, run_id=self.store.run_id, prefix=prefix, direct=fields, manifest=manifest
            )

        if prior is not None:
            settle_on(conn, self.store, {prefix: uses(*prior)}, prior=True)
        c = calls_table.c
        row = conn.execute(select(c.request_ref, c.request_hash, c.response_ref, c.response_hash).where(c.call_id == call_id)).one()
        if (
            (row.request_ref, row.response_ref) != (self.request_ref, self.response_ref)
            or (row.request_ref is not None and row.request_hash != row.request_ref)
            or (row.response_ref is not None and row.response_hash != row.response_ref)
        ):
            raise AuditIntegrityError("Call payload differs from its recorded hash")
        settle_on(conn, self.store, {prefix: uses(self.request_ref, self.response_ref) + self.supplied}, prior=False)


class _MaterializedCall(NamedTuple):
    request_ref: str | None
    response_ref: str | None
    publication: _CallPublication | None


class _LineageParent(NamedTuple):
    parent_token_id: str
    ordinal: int
    run_id: str


def _preflight_was_repeated() -> Exists:
    """Whether a later start of the run completed the same preflight again.

    A preflight without such a successor counts, also when it failed or when
    its start ended before it did.
    """
    later = operations_table.alias("later_operation")
    return exists().where(
        later.c.run_id == operations_table.c.run_id,
        later.c.node_id == operations_table.c.node_id,
        later.c.operation_type == operations_table.c.operation_type,
        later.c.occurrence_index > operations_table.c.occurrence_index,
        later.c.input_data_hash == operations_table.c.input_data_hash,
        later.c.status == "completed",
    )


# Per token lineage, the attempts of each matching token by their position in its last claim at the node.
type _SourceAttempts = dict[str, tuple[Mapping[int, str], ...]]


class _LineageEvidence(NamedTuple):
    run_id: str
    row_id: str
    join_group_id: str | None
    parents: tuple[_LineageParent, ...]
    has_frame: bool


def _refused_call_record(
    *,
    call_id: str | None,
    state_id: str | None,
    operation_id: str | None,
    call_index: int | None,
    call_type: CallType,
    status: CallStatus,
    prepared: _PreparedCallData,
    token_usage: TokenUsage,
    latency_ms: float | None,
    limiter_wait_ms: float | None,
) -> RefusedCallRecord:
    """The call's identity and usage, kept by the refusal event if a fence refuses its row."""
    return RefusedCallRecord(
        call_id=call_id,
        state_id=state_id,
        operation_id=operation_id,
        call_index=call_index,
        call_type=call_type,
        status=status,
        request_hash=prepared.request_hash,
        response_hash=prepared.response_hash,
        prompt_tokens=token_usage.prompt_tokens,
        completion_tokens=token_usage.completion_tokens,
        cached_prompt_tokens=token_usage.cached_prompt_tokens,
        reasoning_tokens=token_usage.reasoning_tokens,
        latency_ms=latency_ms,
        limiter_wait_ms=limiter_wait_ms,
    )


def _exact_parent_key(parent_id: str) -> str:
    """A call parent id as an exact ``str``, for the index-reservation bookkeeping.

    Reservations are keyed by ``(parent id, index)`` in sets and dicts, so a
    subclass's own ``__hash__``/``__eq__`` would run on every lookup, including
    the release that runs while a fence refusal propagates. Judged from the type
    alone (as ``_exact_builtin`` judges), then copied through ``str.__str__``.
    """
    if issubclass(type(parent_id), str):
        return str.__str__(parent_id)
    raise TypeError(f"call parent id holds {type(parent_id).__qualname__}, not str")


def _exact_index_key(call_index: int) -> int:
    """A call index as an exact ``int``, for the index-reservation bookkeeping (see :func:`_exact_parent_key`)."""
    if issubclass(type(call_index), int):
        return int.__int__(call_index)
    raise TypeError(f"call_index holds {type(call_index).__qualname__}, not int")


def _finished_effect(call_type: CallType, status: CallStatus, effect: CallEffect | None) -> CallEffect:
    if status is CallStatus.SENT:
        raise ValueError("Recording a finished call requires a terminal status")
    if effect is None:
        return CallEffect.PAID if call_type is CallType.LLM else CallEffect.READS
    if not isinstance(effect, CallEffect):
        raise TypeError("effect_class must be CallEffect")
    return effect


@dataclass(slots=True)
class _PooledIndexes:
    """Unused positions for the first concurrent HTTP requests and the next free index."""

    next_http: int
    first_http_count: int
    next_index: int


class CallAuditRepository:
    """External call recording and call index allocation for the audit trail."""

    def __init__(
        self,
        db: LandscapeDB,
        ops: DatabaseOps,
        *,
        call_loader: CallLoader,
        payload_store: PayloadStore | None = None,
    ) -> None:
        self._db = db
        self._ops = ops
        self._call_loader = call_loader
        self._payload_store = payload_store

        # Thread-safe call index allocation (internal state, not injected)
        self._call_indices: dict[str, int | _PooledIndexes] = {}
        self._call_index_lock = Lock()
        self._operation_call_indices: dict[str, int] = {}
        self._pending_call_indices: set[tuple[str, int]] = set()
        self._pending_operation_call_indices: set[tuple[str, int]] = set()
        # Source runs are immutable once completed. Retain a small number of
        # validated source-row indexes across sibling call lookups; live runs
        # are never cached. The limit bounds repository lifetime memory.
        self._source_parent_indices: OrderedDict[tuple[str, str, int, str, int], _SourceAttempts] = OrderedDict()
        self._source_parent_builds: dict[tuple[str, str, int, str, int], Future[_SourceAttempts]] = {}
        self._source_parent_index_lock = Lock()
        self._source_parent_index_limit = 16

    def allocate_call_index(
        self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem, first_http_count: int = 0
    ) -> int:
        """Allocate a proposal only for this worker's current claimed state.

        The reservation stands only if the fenced transaction completes: a failure
        after it was taken releases it before the error propagates.
        """
        require_int(first_http_count, "first_http_count", min_value=0)
        require_no_active_transaction(self._db.engine)
        reservation: list[tuple[str, int]] = []
        try:
            with fenced_item_transaction(
                self._db.engine,
                member_token=member_token,
                work_item=work_item,
                verb="allocate_call_index",
            ) as conn:
                self._verify_state_parent(conn, state_id=state_id, run_id=member_token.run_id, token_id=work_item.token_id)
                return self._allocate_call_index_on(conn, state_id, reservation=reservation, first_http_count=first_http_count)
        except BaseException:
            for parent_id, index in reservation:
                self._finish_allocation(parent_id=parent_id, proposed_index=index, recorded_index=None, operation=False)
            raise

    def _allocate_call_index_on(self, conn: Connection, state_id: str, *, reservation: list[tuple[str, int]], first_http_count: int) -> int:
        """Allocate next call index for a state_id (thread-safe).

        Provides centralized call index allocation ensuring UNIQUE(state_id, call_index)
        across all client types (HTTP, LLM) and retry attempts.

        This is the single source of truth for call numbering. All AuditedClient
        instances MUST delegate to this method rather than maintaining their own counters.

        Thread Safety:
            Uses a lock to prevent race conditions when multiple threads allocate
            indices concurrently. Safe for pooled execution scenarios.

        Persistence:
            Counter seeds from the database on first access per state_id,
            so it survives recorder recreation (e.g., on resume). Subsequent
            allocations are process-local proposals. ``record_call`` remembers
            which proposals came from this repository and atomically remaps a
            uniqueness collision at INSERT time, after the external effect,
            without asking the caller to repeat that effect.

        Args:
            state_id: Node state ID to allocate index for
            reservation: Receives the reserved (state_id, index) before it is
                marked pending, for the caller to release if its transaction fails
            first_http_count: For a logical LLM call, leave the first positions
                for the HTTP requests that can run concurrently on this row.

        Returns:
            Sequential call index (0-based), unique within this state_id

        Example:
            # Two different client types, same state_id
            http_client = AuditedHTTPClient(recorder, state_id="state-001")
            llm_client = AuditedLLMClient(recorder, state_id="state-001")

            # Both delegate to same recorder - indices coordinate correctly
            http_client.post(..., response_classifier=classify_response)  # allocates index 0
            llm_client.query(...)   # allocates index 1 (not 0!)
        """
        # Reservations are keyed by exact copies (see _exact_parent_key).
        state_id = _exact_parent_key(state_id)
        with self._call_index_lock:
            if state_id not in self._call_indices:
                # Slow path (once per state_id): seed from database to survive
                # recorder recreation on resume. Without this, a new recorder
                # would restart indices at 0 for any state_id that already has
                # recorded calls, causing UNIQUE(state_id, call_index) violations.
                # The DB query is serialized under the lock — acceptable because
                # it only fires once per state_id per recorder lifetime. All
                # subsequent allocations hit the fast path (no DB access).
                row = conn.execute(select(func.max(calls_table.c.call_index)).where(calls_table.c.state_id == state_id)).fetchone()
                existing_max = row[0] if row is not None and row[0] is not None else -1
                self._call_indices[state_id] = existing_max + 1
            # A logical request can reach admission before all its siblings
            # have started. Keep the initial HTTP range free without waiting
            # for them or creating reservations for requests that may never run.
            cursor = self._call_indices[state_id]
            if isinstance(cursor, _PooledIndexes):
                if first_http_count:
                    idx = cursor.next_index
                    cursor.next_index += 1
                else:
                    idx = cursor.next_http
                    cursor.next_http += 1
                    if cursor.next_http == cursor.first_http_count:
                        self._call_indices[state_id] = cursor.next_index
            elif cursor < first_http_count:
                idx = first_http_count
                self._call_indices[state_id] = _PooledIndexes(cursor, first_http_count, idx + 1)
            else:
                idx = cursor
                self._call_indices[state_id] = idx + 1
            # Recorded for the caller before the reservation exists, so whatever
            # interrupts from here on, the caller can release it.
            reservation.append((state_id, idx))
            self._pending_call_indices.add((state_id, idx))
            return idx

    def allocate_operation_call_index(self, operation_id: str, *, coordination_token: CoordinationToken) -> int:
        """Allocate a proposal for an operation in the current leader's run.

        The reservation stands only if the fenced transaction completes, including
        the leader deadline renewal that follows the body: a failure after it was
        taken releases it before the error propagates.
        """
        require_no_active_transaction(self._db.engine)
        reservation: list[tuple[str, int]] = []
        try:
            with fenced_leader_transaction(
                self._db.engine,
                token=coordination_token,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="allocate_operation_call_index",
            ) as conn:
                self._verify_operation_parent(conn, operation_id=operation_id, run_id=coordination_token.run_id)
                return self._allocate_operation_call_index_on(conn, operation_id, reservation=reservation)
        except BaseException:
            for parent_id, index in reservation:
                self._finish_allocation(parent_id=parent_id, proposed_index=index, recorded_index=None, operation=True)
            raise

    def _allocate_operation_call_index_on(self, conn: Connection, operation_id: str, *, reservation: list[tuple[str, int]]) -> int:
        """Allocate next call index for an operation_id (thread-safe).

        Provides process-local call index proposals within each operation.
        ``record_operation_call`` resolves a cross-process proposal collision
        at the database INSERT boundary. Parallel to ``allocate_call_index``
        for node states.

        Args:
            operation_id: Operation ID to allocate index for
            reservation: Receives the reserved (operation_id, index) before it is
                marked pending, for the caller to release if its transaction fails

        Returns:
            Sequential call index (0-based), unique within this operation_id
        """
        # Reservations are keyed by exact copies (see _exact_parent_key).
        operation_id = _exact_parent_key(operation_id)
        with self._call_index_lock:  # Reuse existing lock
            if operation_id not in self._operation_call_indices:
                # Slow path (once per operation_id): seed from database to survive
                # recorder recreation on resume. Serialized under lock — acceptable
                # because it fires only once per operation_id per recorder lifetime.
                row = conn.execute(select(func.max(calls_table.c.call_index)).where(calls_table.c.operation_id == operation_id)).fetchone()
                existing_max = row[0] if row is not None and row[0] is not None else -1
                self._operation_call_indices[operation_id] = existing_max + 1
            # Fast path: allocate from in-memory counter (no DB access)
            idx = self._operation_call_indices[operation_id]
            self._operation_call_indices[operation_id] += 1
            reservation.append((operation_id, idx))
            self._pending_operation_call_indices.add((operation_id, idx))
            return idx

    def _insert_allocated_call(
        self,
        conn: Connection,
        values: dict[str, object],
        *,
        parent_column: str,
        parent_id: str,
        allocation_is_owned: bool,
        journal_call: PreparedJournalCall | None,
        publication: _CallPublication | None,
        preserve_call_id: bool = False,
    ) -> dict[str, object]:
        """Insert under the parent lock, remapping an owned proposal collision."""
        proposed_index = values["call_index"]
        if type(proposed_index) is not int:
            raise FrameworkBugError("prepared call_index must be an exact integer")

        try:
            candidate_values = dict(values)
            if allocation_is_owned:
                # The caller locked the durable parent before entering this
                # helper. All call writers use that same lock, so inspecting
                # the proposal and choosing its replacement are atomic.
                existing_max, proposal_count = conn.execute(
                    select(
                        func.max(calls_table.c.call_index),
                        func.count().filter(calls_table.c.call_index == proposed_index),
                    ).where(calls_table.c[parent_column] == parent_id)
                ).one()
                if proposal_count:
                    candidate = existing_max + 1
                    candidate_values["call_index"] = candidate
                    if parent_column == "operation_id" and not preserve_call_id:
                        candidate_values["call_id"] = f"call_{parent_id}_{candidate}"
            call_id = candidate_values["call_id"]
            if type(call_id) is not str:
                raise FrameworkBugError("prepared call_id must be an exact string")
            inserted = conn.execute(
                calls_table.insert()
                .values(**candidate_values)
                .returning(calls_table.c.call_id, calls_table.c.request_ref, calls_table.c.response_ref),
                execution_options=journal_call.bind(call_id) if journal_call is not None else {},
            ).one_or_none()
            if inserted is None or tuple(inserted) != (call_id, candidate_values["request_ref"], candidate_values["response_ref"]):
                raise AuditIntegrityError("Expected an exact call insert before payload publication")
            if publication is not None:
                publication.publish_on(conn, call_id=call_id)
            return candidate_values
        except PayloadLedgerError as exc:
            raise LandscapeRecordError("Call payload publication failed") from exc
        except SQLAlchemyError as exc:
            raise LandscapeRecordError(
                f"record_call failed for {parent_column}={parent_id!r} — database rejected audit write: {type(exc).__name__}"
            ) from exc

    def _allocation_context(
        self,
        *,
        parent_id: str,
        call_index: int,
        operation: bool,
    ) -> bool:
        """Return whether this repository allocated the proposed index."""
        with self._call_index_lock:
            pending = self._pending_operation_call_indices if operation else self._pending_call_indices
            return (parent_id, call_index) in pending

    def _finish_allocation(
        self,
        *,
        parent_id: str,
        proposed_index: int,
        recorded_index: int | None,
        operation: bool,
    ) -> None:
        """Release the local reservation and advance the cache past remaps."""
        with self._call_index_lock:
            pending = self._pending_operation_call_indices if operation else self._pending_call_indices
            pending.discard((parent_id, proposed_index))
            if recorded_index is None:
                return
            counters = self._operation_call_indices if operation else self._call_indices
            if parent_id in counters:
                current_index = counters[parent_id]
            else:
                current_index = 0
            next_recorded_index = recorded_index + 1
            if isinstance(current_index, _PooledIndexes):
                current_index.next_index = max(current_index.next_index, next_recorded_index)
                return
            if current_index < next_recorded_index:
                current_index = next_recorded_index
            counters[parent_id] = current_index

    def _pdf_pages(
        self,
        store: RunPayloadStore,
        state_id: str,
        call_id: str,
        response: object,
        *,
        response_ref: str | None,
        response_hash: str | None,
    ) -> _CallPages | None:
        """Classify only a PDF renderer's own filesystem response snapshot."""
        require_no_active_transaction(self._db.engine)
        parent = self._ops.execute_fetchone(
            select(nodes_table.c.node_id, nodes_table.c.plugin_name, nodes_table.c.determinism)
            .join(
                node_states_table,
                (nodes_table.c.node_id == node_states_table.c.node_id) & (nodes_table.c.run_id == node_states_table.c.run_id),
            )
            .where(node_states_table.c.state_id == state_id, node_states_table.c.run_id == store.run_id)
        )
        if parent is None:
            raise AuditIntegrityError("Missing filesystem call parent")
        plan = store.dependencies
        if parent.plugin_name != "pdf_rasterize":
            if plan is not None and plan.is_pdf(parent.node_id):
                raise AuditIntegrityError("Mismatched PDF call parent")
            return None
        if plan is None or not plan.is_pdf(parent.node_id) or type(response) is not dict:
            raise AuditIntegrityError("Missing PDF call receipt or dependency plan")
        if response_hash is None or (response_ref is not None and response_ref != response_hash):
            raise AuditIntegrityError("PDF receipt does not match the supplied response")
        manifest = plan.pdf_dependencies(parent.node_id, cast("PDFRenderReceiptData", response))
        _validate_node_determinism_values([parent.determinism], run_id=store.run_id)
        return _CallPages(call_id, manifest.require_runnable())

    def _prepare_call_payloads(
        self,
        request_data: CallPayload,
        response_data: CallPayload | None,
        error: CallPayload | None,
        request_ref: str | None,
        response_ref: str | None,
        *,
        call_type: CallType,
        status: CallStatus,
        latency_ms: float | None,
        limiter_wait_ms: float | None,
        token_usage: TokenUsage,
        state: _StateCall | None = None,
    ) -> _PreparedCallData:
        """Serialize, hash, and stage call payloads for post-insert storage.

        Shared logic for record_call() and record_operation_call(). Converts
        CallPayload objects to dicts, computes stable hashes, prepares any
        payload bytes that still need storing after the call row exists, and
        serializes the error payload.
        """
        # Validate exactly the error snapshot that will be written. The Call
        # returned by either writer is constructed after the insert commits.
        error_data = error.to_dict() if error is not None else None
        local = validate_call_admission_outcome(
            call_type=call_type,
            status=status,
            error_data=error_data,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            has_response=response_data is not None or response_ref is not None,
            has_provider_usage=token_usage != UNKNOWN_TOKEN_USAGE,
        )
        error_json = canonical_json(error_data) if error_data is not None else None
        if error_data is not None and "request_sent" in error_data and error_data["request_sent"] is False:
            local = True
        try:
            request_body = canonical_json(request_data.to_dict()).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError):
            if not local:
                raise
            request_body = canonical_json({"type": "InvalidCallRequest"}).encode()
        response_dict = response_data.to_dict() if response_data is not None else None

        request_hash = hashlib.sha256(request_body).hexdigest()
        response_hash = stable_hash(response_dict) if response_dict is not None else None
        store = self._payload_store if isinstance(self._payload_store, RunPayloadStore) else None
        pages = None
        if store is not None and state is not None:
            try:
                store = for_claim(store, member_token=state.member_token, work_item=state.work_item)
            except PayloadAuthorityError as exc:
                raise AuditIntegrityError("Call payload store does not match the claimed worker") from exc
            if call_type is CallType.FILESYSTEM and status is CallStatus.SUCCESS:
                pages = self._pdf_pages(
                    store, state.state_id, state.call_id, response_dict, response_ref=response_ref, response_hash=response_hash
                )

        request_bytes = None
        response_bytes = None
        if request_ref is None and self._payload_store is not None:
            request_bytes = request_body
        if response_dict is not None and response_ref is None and self._payload_store is not None:
            response_bytes = canonical_json(response_dict).encode("utf-8")

        return _PreparedCallData(
            request_hash=request_hash,
            request_ref=request_ref,
            response_hash=response_hash,
            response_ref=response_ref,
            error_json=error_json,
            request_bytes=request_bytes,
            response_bytes=response_bytes,
            store=store,
            pages=pages,
            local=local,
        )

    def _adopt_call_refs(self, prepared: _PreparedCallData, *, run_id: str, token: CoordinationToken | None) -> _CallPublication | None:
        store = prepared.store
        refs = tuple(ref for ref in (prepared.request_ref, prepared.response_ref) if ref is not None)
        if store is None:
            raw = self._payload_store
            if (raw is None and refs) or (raw is not None and not isinstance(raw, EphemeralPayloadStore)):
                raise AuditIntegrityError("Call payloads require a bound store")
            return None
        if store.db.engine is not self._db.engine or store.run_id != run_id or not store.authority.active_run:
            raise AuditIntegrityError("Call payload store does not match the active run")
        if token is not None and token != store.authority.token:
            raise AuditIntegrityError("Call payload store does not match the operation leader")
        if (prepared.request_ref is not None and prepared.request_ref != prepared.request_hash) or (
            prepared.response_ref is not None and prepared.response_ref != prepared.response_hash
        ):
            raise AuditIntegrityError("Supplied call payload differs from its hash")
        if not refs:
            return None
        pages = prepared.pages if prepared.response_ref is not None else None
        try:
            supplied = store.verify((*refs, *(() if pages is None else pages.manifest.digests)))
        except (PayloadLedgerError, PayloadIntegrityError, PayloadNotFoundError, OSError, SQLAlchemyError) as exc:
            raise LandscapeRecordError("Call payload adoption failed before insert") from exc
        return _CallPublication(store, supplied, prepared.request_ref, prepared.response_ref, pages)

    def _prepare_journal_call(self, prepared: _PreparedCallData, attached: _MaterializedCall | None = None) -> PreparedJournalCall | None:
        journal = self._db.journal
        if journal is None:
            return None
        return journal.prepare_call(
            request_ref=prepared.request_ref if attached is None else attached.request_ref,
            response_ref=prepared.response_ref if attached is None else attached.response_ref,
            source=prepared.store,
            request_bytes=None if attached is None else prepared.request_bytes,
            response_bytes=None if attached is None else prepared.response_bytes,
        )

    def _materialize_call_ref_after_insert(
        self,
        *,
        call_id: str,
        column_name: str,
        payload_bytes: bytes | None,
    ) -> str | None:
        """Store one payload outside SQL; the caller fences its metadata update."""
        if payload_bytes is None:
            return None
        if self._payload_store is None:
            raise FrameworkBugError(f"_materialize_call_ref_after_insert({call_id!r}, {column_name!r}) requires a payload store")

        try:
            payload_ref = self._payload_store.store(payload_bytes)
        except Exception as exc:
            raise LandscapePostCommitError(
                f"Call {call_id} was recorded, but {column_name} materialization failed: {type(exc).__name__}: {exc}"
            ) from exc
        return payload_ref

    def _materialize_call_refs_after_insert(self, call_id: str, prepared: _PreparedCallData) -> _MaterializedCall:
        """Acquire generated fields together after the initial call is durable."""
        request_ref = prepared.request_ref
        response_ref = prepared.response_ref
        store = prepared.store
        if store is not None:
            fresh: dict[str, bytes] = {}
            request, response = request_ref, response_ref
            if prepared.request_bytes is not None:
                request = prepared.request_hash
                fresh[request] = prepared.request_bytes
            if prepared.response_bytes is not None:
                response = prepared.response_hash
                if response is None:
                    raise AuditIntegrityError("Missing hash for generated call response")
                fresh[response] = prepared.response_bytes
            if not fresh:
                return _MaterializedCall(request_ref, response_ref, None)
            try:
                refs = {ref for ref in (request, response) if ref is not None}
                if prepared.pages is not None:
                    refs.update(prepared.pages.manifest.digests)
                facts = store.verify(refs, content=fresh)
            except (PayloadLedgerError, PayloadIntegrityError, PayloadNotFoundError, OSError, SQLAlchemyError) as exc:
                raise LandscapePostCommitError(f"Call {call_id} was recorded, but payload materialization failed") from exc
            return _MaterializedCall(request, response, _CallPublication(store, facts, request, response, prepared.pages))

        materialized_request_ref = self._materialize_call_ref_after_insert(
            call_id=call_id,
            column_name="request_ref",
            payload_bytes=prepared.request_bytes,
        )
        if materialized_request_ref is not None:
            request_ref = materialized_request_ref

        materialized_response_ref = self._materialize_call_ref_after_insert(
            call_id=call_id,
            column_name="response_ref",
            payload_bytes=prepared.response_bytes,
        )
        if materialized_response_ref is not None:
            response_ref = materialized_response_ref

        return _MaterializedCall(request_ref, response_ref, None)

    def _verify_payload_mode(self, mode: str) -> None:
        store = self._payload_store
        if mode == PayloadRunMode.RUNNABLE:
            if not isinstance(store, RunPayloadStore):
                raise AuditIntegrityError("A RUNNABLE call requires a bound payload store")
        elif mode != PayloadRunMode.AUDIT_ONLY or (store is not None and not isinstance(store, EphemeralPayloadStore)):
            raise AuditIntegrityError("Call payload store does not match the authorized run mode")

    def _verify_state_parent(self, conn: Connection, *, state_id: str, run_id: str, token_id: str) -> None:
        parent = conn.execute(
            select(node_states_table.c.run_id, node_states_table.c.token_id, runs_table.c.payload_mode)
            .join(runs_table, runs_table.c.run_id == node_states_table.c.run_id)
            .where(node_states_table.c.state_id == state_id)
            .with_for_update(of=node_states_table)
        ).one_or_none()
        if parent is None or parent.run_id != run_id or parent.token_id != token_id:
            raise AuditIntegrityError("call parent state does not belong to the claimed work item")
        self._verify_payload_mode(parent.payload_mode)

    def _verify_operation_parent(self, conn: Connection, *, operation_id: str, run_id: str) -> None:
        parent = conn.execute(
            select(operations_table.c.run_id, runs_table.c.payload_mode)
            .join(runs_table, runs_table.c.run_id == operations_table.c.run_id)
            .where(operations_table.c.operation_id == operation_id)
            .with_for_update(of=operations_table)
        ).one_or_none()
        if parent is None or parent.run_id != run_id:
            raise AuditIntegrityError("call parent operation does not belong to the authorized run")
        self._verify_payload_mode(parent.payload_mode)

    @staticmethod
    def _call_run_on(conn: Connection, call_id: str, *, require_outcome: bool = True) -> tuple[str, CallType] | None:
        call = conn.execute(
            select(calls_table.c.state_id, calls_table.c.operation_id, calls_table.c.call_type, calls_table.c.status).where(
                calls_table.c.call_id == call_id
            )
        ).one_or_none()
        if call is None or (require_outcome and CallStatus(call.status) is CallStatus.SENT):
            return None
        if call.state_id is not None:
            run_id = conn.execute(select(node_states_table.c.run_id).where(node_states_table.c.state_id == call.state_id)).scalar_one()
        else:
            run_id = conn.execute(
                select(operations_table.c.run_id).where(operations_table.c.operation_id == call.operation_id)
            ).scalar_one()
        return run_id, CallType(call.call_type)

    @classmethod
    def _verify_source_call(cls, conn: Connection, *, source_call_id: str | None, current_run_id: str, call_type: CallType) -> None:
        if source_call_id is None:
            return
        source = cls._call_run_on(conn, source_call_id)
        run = conn.execute(
            select(runs_table.c.run_mode, runs_table.c.replay_from_run_id).where(runs_table.c.run_id == current_run_id)
        ).one_or_none()
        if (
            source is None
            or run is None
            or run.run_mode == RunMode.LIVE.value
            or source[0] != run.replay_from_run_id
            or source[1] is not call_type
        ):
            raise AuditIntegrityError("source call is missing, outside the configured source run, or has a different call type")

    @staticmethod
    def _update_call_refs_on(
        conn: Connection, *, call_id: str, materialized: _MaterializedCall, journal_call: PreparedJournalCall | None
    ) -> None:
        c = calls_table.c
        prior = conn.execute(
            select(c.request_ref, c.response_ref, c.request_hash, c.response_hash).where(c.call_id == call_id).with_for_update()
        ).one()
        if (
            (prior.request_ref is not None and prior.request_ref != materialized.request_ref)
            or (prior.response_ref is not None and prior.response_ref != materialized.response_ref)
            or (materialized.request_ref is not None and prior.request_hash != materialized.request_ref)
            or (materialized.response_ref is not None and prior.response_hash != materialized.response_ref)
        ):
            raise AuditIntegrityError("Call changed before payload attachment")
        result = conn.execute(
            calls_table.update()
            .where(calls_table.c.call_id == bindparam("journal_call_id", call_id))
            .values(request_ref=materialized.request_ref, response_ref=materialized.response_ref),
            execution_options=journal_call.bind(call_id) if journal_call is not None else {},
        )
        if result.rowcount != 1:
            raise AuditIntegrityError("call disappeared before payload materialization")
        if materialized.publication is not None:
            materialized.publication.publish_on(conn, call_id=call_id, prior=(prior.request_ref, prior.response_ref))

    def _record_call_payload_refs(
        self,
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        state_id: str,
        call_id: str,
        materialized: _MaterializedCall,
        journal_call: PreparedJournalCall | None,
    ) -> None:
        """Revalidate the item after storage before attaching payload references."""
        with fenced_item_transaction(
            self._db.engine,
            member_token=member_token,
            work_item=work_item,
            verb="record_call_payload_refs",
        ) as conn:
            self._verify_state_parent(conn, state_id=state_id, run_id=member_token.run_id, token_id=work_item.token_id)
            self._update_call_refs_on(conn, call_id=call_id, materialized=materialized, journal_call=journal_call)

    def _record_operation_call_payload_refs(
        self,
        *,
        coordination_token: CoordinationToken,
        operation_id: str,
        call_id: str,
        materialized: _MaterializedCall,
        journal_call: PreparedJournalCall | None,
    ) -> None:
        """Revalidate leadership after storage before attaching payload references."""
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="record_operation_call_payload_refs",
        ) as conn:
            self._verify_operation_parent(conn, operation_id=operation_id, run_id=coordination_token.run_id)
            self._update_call_refs_on(conn, call_id=call_id, materialized=materialized, journal_call=journal_call)

    def _prepare_finished_insert(
        self, prepared: _PreparedCallData, run_id: str, token: CoordinationToken | None, identity: str
    ) -> tuple[_PreparedCallData, _CallPublication | None, PreparedJournalCall | None]:
        publication = self._adopt_call_refs(prepared, run_id=run_id, token=token)
        if not prepared.local or (prepared.request_bytes is None and prepared.response_bytes is None):
            return prepared, publication, self._prepare_journal_call(prepared)
        attached = self._stage_request(identity, prepared)
        journal = self._prepare_journal_call(prepared, attached)
        return (
            prepared._replace(
                request_bytes=None, response_bytes=None, request_ref=attached.request_ref, response_ref=attached.response_ref
            ),
            attached.publication,
            journal,
        )

    def _stage_request(self, identity: str, prepared: _PreparedCallData) -> _MaterializedCall:
        try:
            return self._materialize_call_refs_after_insert(identity, prepared)
        except LandscapePostCommitError as exc:
            raise LandscapeRecordError("Call request materialization failed before dispatch") from exc

    @contextmanager
    def _dispatch_transaction(self, call: Call, state: _StateCall | None, leader: CoordinationToken | None) -> Iterator[Connection]:
        if state is not None:
            with fenced_item_transaction(
                self._db.engine, member_token=state.member_token, work_item=state.work_item, verb="record_call"
            ) as conn:
                self._verify_state_parent(
                    conn, state_id=state.state_id, run_id=state.member_token.run_id, token_id=state.work_item.token_id
                )
                yield conn
        elif leader is not None and call.operation_id is not None:
            with fenced_leader_transaction(
                self._db.engine, token=leader, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="record_operation_call"
            ) as conn:
                self._verify_operation_parent(conn, operation_id=call.operation_id, run_id=leader.run_id)
                yield conn
        else:
            raise FrameworkBugError("Dispatch requires exactly one authorized parent")

    def begin_call(
        self,
        *,
        call_index: int,
        call_type: CallType,
        effect_class: CallEffect,
        request_data: CallPayload,
        state_id: str | None = None,
        operation_id: str | None = None,
        member_token: WorkerMembershipToken | None = None,
        work_item: TokenWorkItem | None = None,
        coordination_token: CoordinationToken | None = None,
        approved_prompt_artifact_hash: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> PendingCall:
        """Commit an admitted request and return authority to settle that row once."""
        operation = operation_id is not None
        parent = _exact_parent_key(operation_id if operation_id is not None else state_id or "")
        index = _exact_index_key(call_index)
        recorded: int | None = None
        try:
            require_no_active_transaction(self._db.engine)
            if call_id is not None and (call_type is not CallType.LLM or type(call_id) is not str or not call_id or len(call_id) > 64):
                raise ValueError("Explicit call_id requires a physical LLM call and 1 to 64 characters")
            if created_at is not None and (type(created_at) is not datetime or created_at.tzinfo is None):
                raise ValueError("Explicit call created_at must be an aware datetime")
            state = None
            if state_id is not None and member_token is not None and work_item is not None and not operation and coordination_token is None:
                identity = call_id or generate_id()
                state = _StateCall(state_id, identity, member_token, work_item)
                run_id = member_token.run_id
            elif operation and coordination_token is not None and state_id is None and member_token is None and work_item is None:
                identity = call_id or f"call_{parent}_{index}"
                run_id = coordination_token.run_id
            else:
                raise ValueError("Dispatch requires exactly one authorized parent")
            store = self._payload_store if isinstance(self._payload_store, RunPayloadStore) else None
            if store is not None:
                if state is None:
                    store = store.for_operation(parent)
                else:
                    store = for_claim(store, member_token=state.member_token, work_item=state.work_item)
            refusal = None
            try:
                body = canonical_json(request_data.to_dict()).encode()
            except (TypeError, ValueError, OverflowError, RecursionError):
                body = canonical_json({"type": "InvalidCallRequest"}).encode()
                refusal = canonical_json({"type": "InvalidCallRequest", "request_sent": False})
            digest = hashlib.sha256(body).hexdigest()
            prepared = _PreparedCallData(
                digest, None, None, None, refusal, body if self._payload_store is not None else None, None, store, None
            )
            self._adopt_call_refs(prepared, run_id=run_id, token=coordination_token)
            attached = self._stage_request(identity, prepared)
            journal = self._prepare_journal_call(prepared, attached)
            timestamp = created_at or now()
            opened = Call(
                call_id=identity,
                call_type=call_type,
                call_index=index,
                state_id=state_id,
                operation_id=operation_id,
                status=CallStatus.SENT if refusal is None else CallStatus.ERROR,
                effect_class=effect_class,
                request_hash=digest,
                request_ref=attached.request_ref,
                error_json=refusal,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                created_at=timestamp,
                settled_at=None if refusal is None else timestamp,
            )
            owned = self._allocation_context(parent_id=parent, call_index=index, operation=operation)
            with self._dispatch_transaction(opened, state, coordination_token) as conn:
                values = self._insert_allocated_call(
                    conn,
                    {
                        "call_id": identity,
                        "call_type": call_type,
                        "call_index": index,
                        "state_id": state_id,
                        "operation_id": operation_id,
                        "status": opened.status,
                        "effect_class": effect_class,
                        "request_hash": digest,
                        "request_ref": opened.request_ref,
                        "response_ref": None,
                        "error_json": refusal,
                        "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
                        "created_at": timestamp,
                        "settled_at": opened.settled_at,
                    },
                    parent_column="operation_id" if operation else "state_id",
                    parent_id=parent,
                    allocation_is_owned=owned,
                    journal_call=journal,
                    publication=attached.publication,
                    preserve_call_id=call_id is not None,
                )
            recorded = cast(int, values["call_index"])
            if recorded != index:
                opened = replace(opened, call_index=recorded, call_id=cast(str, values["call_id"]))
            if refusal is not None:
                raise InvalidCallRequest(opened.call_id)
        finally:
            self._finish_allocation(parent_id=parent, proposed_index=index, recorded_index=recorded, operation=operation)
        return PendingCall(partial(self._settle_call, opened, state, coordination_token, store))

    def _settle_call(
        self,
        opened: Call,
        state: _StateCall | None,
        leader: CoordinationToken | None,
        store: RunPayloadStore | None,
        *,
        status: CallStatus,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        settled_at: datetime | None = None,
    ) -> Call:
        require_no_active_transaction(self._db.engine)
        _finished_effect(opened.call_type, status, opened.effect_class)
        if type(token_usage) is not TokenUsage:
            raise TypeError("token_usage must be TokenUsage")
        if settled_at is not None and (type(settled_at) is not datetime or settled_at.tzinfo is None):
            raise ValueError("Explicit settlement time must be an aware datetime")
        response = canonical_json(response_data.to_dict()).encode() if response_data is not None else None
        outcome = replace(
            opened,
            status=status,
            settled_at=settled_at or now(),
            error_json=canonical_json(error.to_dict()) if error is not None else None,
            response_hash=hashlib.sha256(response).hexdigest() if response is not None else None,
            returned_model=response_data.model if isinstance(response_data, LLMCallResponse) else None,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            prompt_tokens=token_usage.prompt_tokens,
            completion_tokens=token_usage.completion_tokens,
            cached_prompt_tokens=token_usage.cached_prompt_tokens,
            reasoning_tokens=token_usage.reasoning_tokens,
        )
        prepared = _PreparedCallData(
            outcome.request_hash,
            None,
            outcome.response_hash,
            None,
            outcome.error_json,
            None,
            response if self._payload_store is not None else None,
            store,
            None,
        )
        failure = None
        try:
            try:
                attached = self._materialize_call_refs_after_insert(outcome.call_id, prepared)
            except LandscapePostCommitError as exc:
                failure = exc
                attached = _MaterializedCall(None, None, None)
            journal = self._prepare_journal_call(prepared, attached)
            result = replace(outcome, response_ref=attached.response_ref)
            with self._dispatch_transaction(outcome, state, leader) as conn:
                self._settle_on(conn, result, journal, attached.publication)
        except (RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError):
            # A former holder may finish just this attempt. Publishing further
            # payload sites still requires current run or item authority.
            with self._db.write_connection() as conn:
                self._settle_on(conn, outcome, None, None)
            result = outcome
        if failure is not None:
            raise failure
        return result

    @staticmethod
    def _settle_on(conn: Connection, call: Call, journal: PreparedJournalCall | None, publication: _CallPublication | None) -> None:
        c = calls_table.c
        result = conn.execute(
            calls_table.update()
            .where(
                c.call_id == bindparam("journal_call_id", call.call_id),
                c.status == CallStatus.SENT,
                c.call_index == call.call_index,
                c.request_hash == call.request_hash,
                c.operation_id == call.operation_id,
                c.state_id == call.state_id,
                c.call_type == call.call_type,
                c.effect_class == call.effect_class,
            )
            .values(
                status=call.status,
                settled_at=call.settled_at,
                response_hash=call.response_hash,
                response_ref=call.response_ref,
                error_json=call.error_json,
                latency_ms=call.latency_ms,
                limiter_wait_ms=call.limiter_wait_ms,
                prompt_tokens=call.prompt_tokens,
                completion_tokens=call.completion_tokens,
                cached_prompt_tokens=call.cached_prompt_tokens,
                reasoning_tokens=call.reasoning_tokens,
                returned_model=call.returned_model,
            ),
            execution_options=journal.bind(call.call_id) if journal is not None else {},
        )
        if result.rowcount != 1:
            raise AuditIntegrityError("Call settlement requires the matching sent attempt")
        if publication is not None:
            publication._replace(request_ref=call.request_ref).publish_on(conn, call_id=call.call_id, prior=(call.request_ref, None))

    def record_call(
        self,
        state_id: str,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        """Record an external call for a node state.

        Args:
            state_id: The node_state this call belongs to
            call_index: 0-based index of this call within the state
            call_type: Type of external call (LLM, HTTP, SQL, FILESYSTEM)
            status: Outcome of the call (SUCCESS, ERROR)
            request_data: Request payload (CallPayload — serialized internally)
            response_data: Response payload (CallPayload — serialized internally, optional for errors)
            error: Error payload if status is ERROR (CallPayload — serialized internally)
            latency_ms: Provider duration in milliseconds
            limiter_wait_ms: Time in rate-limit acquisition, if measured
            token_usage: Admitted provider usage. Unreported measures stay NULL,
                including failed calls. Only prompt, completion, cached prompt,
                and reasoning measures have durable columns; provider totals
                and Anthropic cache measures remain in response_data evidence.
            request_ref: Optional payload store reference for request
            response_ref: Optional payload store reference for response
            approved_prompt_artifact_hash: Cross-DB hash anchor (Phase 5b Task 9).
                When this LLM-transform call is downstream of an interpretation
                event the L3 plugin forwards the SHA-256 of the resolved prompt
                template string here; the value MUST equal
                ``interpretation_events.approved_prompt_artifact_hash`` in the
                session audit DB for the same resolved string. ``None`` for
                non-LLM calls or for LLM transforms not downstream of an
                interpretation event.

        Returns:
            The recorded Call model

        Note:
            A duplicate repository-allocated ``(state_id, call_index)`` is
            remapped atomically because the represented external effect has
            already occurred. A duplicate explicit index that bypassed this
            repository's allocator remains an integrity error.
            Invalid state_id will raise IntegrityError due to foreign key constraint.
            Call indices should be allocated via allocate_call_index() for coordination.
        """
        # The caller may hold a reservation for this (state, index) from allocate_call_index:
        # release it when the call ends, whether it is recorded, refused by a fence or
        # refused at entry, by the exact key the allocator stored.
        reservation_parent = _exact_parent_key(state_id)
        reservation_index = _exact_index_key(call_index)
        recorded_index: int | None = None
        try:
            # Validate the cross-DB prompt-hash anchor BEFORE inserting. The Call
            # dataclass enforces the same invariant in __post_init__, but that runs
            # AFTER execute_insert — a bad hash would commit to `calls` and only then
            # raise. Checking here keeps the audit trail pristine (Tier 1): a bad
            # hash leaves zero rows (elspeth-a94e626a36).
            effect_class = _finished_effect(call_type, status, effect_class)
            validate_approved_prompt_artifact_hash(call_type, approved_prompt_artifact_hash)
            if type(token_usage) is not TokenUsage:
                raise TypeError("token_usage must be TokenUsage")

            explicit_call_id = call_id is not None
            if explicit_call_id and (type(call_id) is not str or not call_id or len(call_id) > 64):
                raise ValueError("Explicit call_id must be a non-empty string of at most 64 characters")
            if explicit_call_id and (call_type is not CallType.LLM or source_call_id is not None):
                raise ValueError("Explicit call_id is reserved for physical LLM outcomes")
            call_id = generate_id() if call_id is None else call_id
            returned_model = response_data.model if isinstance(response_data, LLMCallResponse) else None
            if created_at is not None and (type(created_at) is not datetime or created_at.tzinfo is None):
                raise ValueError("Explicit call created_at must be an aware datetime")
            timestamp = now() if created_at is None else created_at
            prepared = self._prepare_call_payloads(
                request_data,
                response_data,
                error,
                request_ref,
                response_ref,
                call_type=call_type,
                status=status,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                token_usage=token_usage,
                state=_StateCall(state_id, call_id, member_token, work_item),
            )
            # Built before the fence: a value the refused record cannot hold fails
            # here, where no refusal exists yet to be replaced.
            refused_call = _refused_call_record(
                call_id=call_id,
                state_id=state_id,
                operation_id=None,
                call_index=call_index,
                call_type=call_type,
                status=status,
                prepared=prepared,
                token_usage=token_usage,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
            )
            refused_work_item = RefusedCallWorkItem(work_item_id=work_item.work_item_id, attempt=work_item.attempt)

            values: dict[str, object] = {
                "call_id": call_id,
                "state_id": state_id,
                "operation_id": None,  # State call, not operation call
                "call_index": call_index,
                "call_type": call_type,
                "status": status,
                "request_hash": prepared.request_hash,
                "request_ref": prepared.request_ref,
                "response_hash": prepared.response_hash,
                "response_ref": prepared.response_ref,
                "returned_model": returned_model,
                "source_call_id": source_call_id,
                "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
                "prompt_tokens": token_usage.prompt_tokens,
                "completion_tokens": token_usage.completion_tokens,
                "cached_prompt_tokens": token_usage.cached_prompt_tokens,
                "reasoning_tokens": token_usage.reasoning_tokens,
                "error_json": prepared.error_json,
                "latency_ms": latency_ms,
                "limiter_wait_ms": limiter_wait_ms,
                "settled_at": timestamp,
                "effect_class": effect_class,
                "created_at": timestamp,
            }

            allocation_is_owned = self._allocation_context(
                parent_id=reservation_parent,
                call_index=reservation_index,
                operation=False,
            )
            try:
                prepared, publication, journal_call = self._prepare_finished_insert(prepared, member_token.run_id, None, call_id)
                values.update(request_ref=prepared.request_ref, response_ref=prepared.response_ref)
                with fenced_item_transaction(
                    self._db.engine,
                    member_token=member_token,
                    work_item=work_item,
                    verb="record_call",
                ) as conn:
                    self._verify_state_parent(conn, state_id=state_id, run_id=member_token.run_id, token_id=work_item.token_id)
                    self._verify_source_call(conn, source_call_id=source_call_id, current_run_id=member_token.run_id, call_type=call_type)
                    values = self._insert_allocated_call(
                        conn,
                        values,
                        parent_column="state_id",
                        parent_id=reservation_parent,
                        allocation_is_owned=allocation_is_owned,
                        journal_call=journal_call,
                        publication=publication,
                        preserve_call_id=explicit_call_id,
                    )
                call_id = str(values["call_id"])
                recorded_value = values["call_index"]
                if type(recorded_value) is not int:
                    raise FrameworkBugError("inserted state call returned a non-integer call_index")
                recorded_index = recorded_value
                call_index = recorded_index
            except SchedulerLeaseLostError:
                # The call already happened; with its row refused, the refusal
                # event is its only durable record.
                self._record_refused_state_call(member_token, refused_work_item, refused_call, fence="item")
                raise
            except RunMembershipLostError:
                self._record_refused_state_call(member_token, refused_work_item, refused_call, fence="membership")
                raise
        finally:
            self._finish_allocation(
                parent_id=reservation_parent,
                proposed_index=reservation_index,
                recorded_index=recorded_index,
                operation=False,
            )
        materialized = self._materialize_call_refs_after_insert(call_id, prepared)
        if prepared.request_bytes is not None or prepared.response_bytes is not None:
            try:
                self._record_call_payload_refs(
                    member_token=member_token,
                    work_item=work_item,
                    state_id=state_id,
                    call_id=call_id,
                    materialized=materialized,
                    journal_call=self._prepare_journal_call(prepared, materialized),
                )
            except (SQLAlchemyError, AuditIntegrityError, PayloadLedgerError, PayloadNotFoundError, OSError, UnicodeDecodeError) as exc:
                raise LandscapePostCommitError(f"Call {call_id} was recorded, but payload reference update failed") from exc

        return Call(
            call_id=call_id,
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_hash=prepared.request_hash,
            settled_at=timestamp,
            effect_class=effect_class,
            created_at=timestamp,
            state_id=state_id,
            operation_id=None,
            request_ref=materialized.request_ref,
            response_hash=prepared.response_hash,
            response_ref=materialized.response_ref,
            returned_model=returned_model,
            source_call_id=source_call_id,
            error_json=prepared.error_json,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            prompt_tokens=token_usage.prompt_tokens,
            completion_tokens=token_usage.completion_tokens,
            cached_prompt_tokens=token_usage.cached_prompt_tokens,
            reasoning_tokens=token_usage.reasoning_tokens,
        )

    def _record_refused_state_call(
        self,
        member_token: WorkerMembershipToken,
        work_item: RefusedCallWorkItem,
        refused_call: RefusedCallRecord,
        *,
        fence: Literal["membership", "item"],
    ) -> None:
        record_refused_call(
            self._db.engine,
            run_id=member_token.run_id,
            worker_id=member_token.worker_id,
            leader_epoch=None,
            verb="record_call",
            fence=fence,
            refused_call=refused_call,
            work_item=work_item,
        )

    def record_operation_call(
        self,
        operation_id: str,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        coordination_token: CoordinationToken,
        call_index: int | None = None,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        """Record an external call made during an operation.

        This is the operation equivalent of record_call() - attributes calls
        to operations instead of node_states.

        Args:
            operation_id: The operation this call belongs to
            call_type: Type of external call (LLM, HTTP, SQL, FILESYSTEM)
            status: Outcome of the call (SUCCESS, ERROR)
            request_data: Request payload (CallPayload — serialized internally)
            response_data: Response payload (CallPayload — serialized internally, optional for errors)
            error: Error details if status is ERROR (stored as JSON)
            latency_ms: Provider duration in milliseconds
            limiter_wait_ms: Time in rate-limit acquisition, if measured
            token_usage: Admitted provider usage with unknown measures stored
                as NULL. Provider-specific additional measures remain in the
                response payload, rather than being inferred or normalized.
            request_ref: Optional payload store reference for request
            response_ref: Optional payload store reference for response

        Returns:
            The recorded Call model
        """
        # A caller's reservation from allocate_operation_call_index, or the one this call takes,
        # is released when the call ends, whether it is recorded, refused by a fence or
        # refused at entry, by the exact key the allocator stored.
        reservation_parent = _exact_parent_key(operation_id)
        reservation_index = None if call_index is None else _exact_index_key(call_index)
        recorded_index: int | None = None
        try:
            # Validate the cross-DB prompt-hash anchor BEFORE inserting (see the
            # state-parented record_call for rationale): a bad hash must leave zero
            # `calls` rows rather than commit and then raise from Call.__post_init__
            # (elspeth-a94e626a36).
            effect_class = _finished_effect(call_type, status, effect_class)
            validate_approved_prompt_artifact_hash(call_type, approved_prompt_artifact_hash)
            if type(token_usage) is not TokenUsage:
                raise TypeError("token_usage must be TokenUsage")

            explicit_call_id = call_id is not None
            if explicit_call_id and (type(call_id) is not str or not call_id or len(call_id) > 64):
                raise ValueError("Explicit call_id must be a non-empty string of at most 64 characters")
            if explicit_call_id and (call_type is not CallType.LLM or source_call_id is not None):
                raise ValueError("Explicit call_id is reserved for physical LLM outcomes")
            if created_at is not None and (type(created_at) is not datetime or created_at.tzinfo is None):
                raise ValueError("Explicit call created_at must be an aware datetime")
            prepared = self._prepare_call_payloads(
                request_data,
                response_data,
                error,
                request_ref,
                response_ref,
                call_type=call_type,
                status=status,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                token_usage=token_usage,
            )
            if prepared.store is not None:
                prepared = prepared._replace(store=prepared.store.for_operation(operation_id))
            # Built before the index allocation and the fence: a value the refused
            # record cannot hold fails here, where no refusal exists yet to be
            # replaced. Until an index is allocated the record carries the index
            # (and any generated id) as absent, never a placeholder.
            refused_call = _refused_call_record(
                call_id=call_id,
                state_id=None,
                operation_id=operation_id,
                call_index=call_index,
                call_type=call_type,
                status=status,
                prepared=prepared,
                token_usage=token_usage,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
            )
            try:
                prepared, publication, journal_call = self._prepare_finished_insert(
                    prepared, coordination_token.run_id, coordination_token, call_id or operation_id
                )
                if call_index is None:
                    call_index = self.allocate_operation_call_index(reservation_parent, coordination_token=coordination_token)
                    reservation_index = call_index
            except RunLeadershipLostError:
                # Adoption uses the same authority before index allocation. Preserve
                # an already assigned identity without fabricating an unassigned one.
                if reservation_index is not None and call_id is None:
                    refused_call = replace(refused_call, call_id=f"call_{reservation_parent}_{reservation_index}")
                record_refused_call(
                    self._db.engine,
                    run_id=coordination_token.run_id,
                    worker_id=coordination_token.worker_id,
                    leader_epoch=coordination_token.leader_epoch,
                    verb="allocate_operation_call_index" if reservation_index is None else "record_operation_call",
                    fence="leader",
                    refused_call=refused_call,
                    work_item=None,
                )
                raise
            index_key = _exact_index_key(call_index)
            call_id = f"call_{reservation_parent}_{index_key}" if call_id is None else call_id
            refused_call = replace(refused_call, call_id=call_id, call_index=index_key)
            returned_model = response_data.model if isinstance(response_data, LLMCallResponse) else None
            timestamp = now() if created_at is None else created_at

            values: dict[str, object] = {
                "call_id": call_id,
                "state_id": None,  # NOT a node_state call
                "operation_id": operation_id,  # Operation call
                "call_index": call_index,
                "call_type": call_type,
                "status": status,
                "request_hash": prepared.request_hash,
                "request_ref": prepared.request_ref,
                "response_hash": prepared.response_hash,
                "response_ref": prepared.response_ref,
                "returned_model": returned_model,
                "source_call_id": source_call_id,
                "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
                "prompt_tokens": token_usage.prompt_tokens,
                "completion_tokens": token_usage.completion_tokens,
                "cached_prompt_tokens": token_usage.cached_prompt_tokens,
                "reasoning_tokens": token_usage.reasoning_tokens,
                "error_json": prepared.error_json,
                "latency_ms": latency_ms,
                "limiter_wait_ms": limiter_wait_ms,
                "settled_at": timestamp,
                "effect_class": effect_class,
                "created_at": timestamp,
            }

            allocation_is_owned = self._allocation_context(
                parent_id=reservation_parent,
                call_index=index_key,
                operation=True,
            )
            try:
                with fenced_leader_transaction(
                    self._db.engine,
                    token=coordination_token,
                    window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                    verb="record_operation_call",
                ) as conn:
                    self._verify_operation_parent(conn, operation_id=operation_id, run_id=coordination_token.run_id)
                    self._verify_source_call(
                        conn, source_call_id=source_call_id, current_run_id=coordination_token.run_id, call_type=call_type
                    )
                    values = self._insert_allocated_call(
                        conn,
                        values,
                        parent_column="operation_id",
                        parent_id=reservation_parent,
                        allocation_is_owned=allocation_is_owned,
                        journal_call=journal_call,
                        publication=publication,
                        preserve_call_id=explicit_call_id,
                    )
                call_id = str(values["call_id"])
                recorded_value = values["call_index"]
                if type(recorded_value) is not int:
                    raise FrameworkBugError("inserted operation call returned a non-integer call_index")
                recorded_index = recorded_value
                call_index = recorded_index
            except RunLeadershipLostError:
                # The call already happened; with its row refused, the refusal
                # event is its only durable record.
                record_refused_call(
                    self._db.engine,
                    run_id=coordination_token.run_id,
                    worker_id=coordination_token.worker_id,
                    leader_epoch=coordination_token.leader_epoch,
                    verb="record_operation_call",
                    fence="leader",
                    refused_call=refused_call,
                    work_item=None,
                )
                raise
        finally:
            if reservation_index is not None:
                self._finish_allocation(
                    parent_id=reservation_parent,
                    proposed_index=reservation_index,
                    recorded_index=recorded_index,
                    operation=True,
                )
        materialized = self._materialize_call_refs_after_insert(call_id, prepared)

        if prepared.request_bytes is not None or prepared.response_bytes is not None:
            try:
                self._record_operation_call_payload_refs(
                    coordination_token=coordination_token,
                    operation_id=operation_id,
                    call_id=call_id,
                    materialized=materialized,
                    journal_call=self._prepare_journal_call(prepared, materialized),
                )
            except (SQLAlchemyError, AuditIntegrityError, PayloadLedgerError, PayloadNotFoundError, OSError, UnicodeDecodeError) as exc:
                raise LandscapePostCommitError(f"Call {call_id} was recorded, but payload reference update failed") from exc

        return Call(
            call_id=call_id,
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_hash=prepared.request_hash,
            settled_at=timestamp,
            effect_class=effect_class,
            created_at=timestamp,
            state_id=None,
            operation_id=operation_id,
            request_ref=materialized.request_ref,
            response_hash=prepared.response_hash,
            response_ref=materialized.response_ref,
            returned_model=returned_model,
            source_call_id=source_call_id,
            error_json=prepared.error_json,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            prompt_tokens=token_usage.prompt_tokens,
            completion_tokens=token_usage.completion_tokens,
            cached_prompt_tokens=token_usage.cached_prompt_tokens,
            reasoning_tokens=token_usage.reasoning_tokens,
        )

    def get_operation_calls(self, operation_id: str) -> list[Call]:
        """Get external calls for an operation.

        Args:
            operation_id: Operation ID

        Returns:
            List of Call models, ordered by call_index
        """
        query = select(calls_table).where(calls_table.c.operation_id == operation_id).order_by(calls_table.c.call_index)
        db_rows = self._ops.execute_fetchall(query)
        return [self._call_loader.load(r) for r in db_rows]

    def get_all_operation_calls_for_run(self, run_id: str) -> list[Call]:
        """Get all operation-parented calls for a run (batch query).

        Fetches all calls where operation_id is NOT NULL and the operation
        belongs to the given run. This replaces per-operation get_operation_calls()
        loops in the exporter.

        Args:
            run_id: Run ID

        Returns:
            List of Call models, ordered by operation_id then call_index
        """
        query = (
            select(calls_table)
            .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
            .where(operations_table.c.run_id == run_id)
            .order_by(calls_table.c.operation_id, calls_table.c.call_index)
        )
        db_rows = self._ops.execute_fetchall(query)
        return [self._call_loader.load(r) for r in db_rows]

    def get_all_calls_for_run(self, run_id: str) -> list[Call]:
        """Enumerate both state and operation calls with a stable total order."""
        query = (
            select(calls_table)
            .outerjoin(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
            .outerjoin(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
            .where(or_(node_states_table.c.run_id == run_id, operations_table.c.run_id == run_id))
            .order_by(calls_table.c.created_at, calls_table.c.call_id)
        )
        return [self._call_loader.load(row) for row in self._ops.execute_fetchall(query)]

    def record_verification_decision(
        self,
        *,
        current_run_id: str,
        current_call_id: str,
        source_run_id: str,
        source_call_id: str | None,
        is_match: bool | None,
        differences_json: str,
        coordination_token: CoordinationToken,
    ) -> CallVerification:
        """Persist one comparison, checking both call owners in the same transaction."""
        if type(is_match) not in (bool, type(None)):
            raise TypeError("is_match must be bool or None")
        try:
            differences = canonical_json_loads(differences_json)
        except ValueError as exc:
            raise ValueError("differences_json must be valid finite JSON") from exc
        if type(differences) is not dict:
            raise ValueError("differences_json must encode an object")
        if is_match is True and (source_call_id is None or differences):
            raise ValueError("matching verification requires a source call and no differences")
        if current_run_id == source_run_id:
            raise AuditIntegrityError("verification source and current runs must differ")
        recorded_at = now()
        if coordination_token.run_id != current_run_id:
            raise AuditIntegrityError("verification decision token does not belong to the current run")
        with fenced_leader_transaction(
            self._db.engine,
            token=coordination_token,
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            verb="record_verification_decision",
        ) as conn:
            run = conn.execute(
                select(runs_table.c.run_mode, runs_table.c.replay_from_run_id).where(runs_table.c.run_id == current_run_id)
            ).one_or_none()
            if run is None or run.run_mode != RunMode.VERIFY.value or run.replay_from_run_id != source_run_id:
                raise AuditIntegrityError("verification run does not name the configured source run")
            current = self._call_run_on(conn, current_call_id)
            if current is None or current[0] != current_run_id:
                raise AuditIntegrityError("verification current call is missing or belongs to another run")
            if source_call_id is not None:
                source = self._call_run_on(conn, source_call_id)
                if source is None or source[0] != source_run_id or source[1] is not current[1]:
                    raise AuditIntegrityError("verification source call is missing, belongs to another run, or has another type")
            conn.execute(
                call_verifications_table.insert().values(
                    current_call_id=current_call_id,
                    current_run_id=coordination_token.run_id,
                    source_run_id=run.replay_from_run_id,
                    source_call_id=source_call_id,
                    is_match=is_match,
                    differences_json=canonical_json(differences),
                    recorded_at=recorded_at,
                )
            )
        return CallVerification(
            current_call_id=current_call_id,
            current_run_id=current_run_id,
            source_run_id=source_run_id,
            source_call_id=source_call_id,
            is_match=is_match,
            differences_json=canonical_json(differences),
            recorded_at=recorded_at,
        )

    def get_verification_decision(self, current_call_id: str) -> CallVerification | None:
        with self._db.read_only_connection() as conn:
            return get_verification_decision(conn, current_call_id)

    def get_verification_decisions_for_run(self, current_run_id: str) -> list[CallVerification]:
        with self._db.read_only_connection() as conn:
            return get_verification_decisions_for_run(conn, current_run_id)

    def iter_verification_decisions_for_run(self, current_run_id: str, *, batch_size: int) -> Iterator[CallVerification]:
        with self._db.read_only_connection() as conn:
            yield from iter_verification_decisions_for_run(conn, current_run_id, batch_size=batch_size)

    def get_verification_decisions_for_calls(self, current_run_id: str, current_call_ids: Collection[str]) -> list[CallVerification]:
        with self._db.read_only_connection() as conn:
            return get_verification_decisions_for_calls(conn, current_run_id, current_call_ids)

    def find_call_by_request_hash(
        self,
        run_id: str,
        call_type: CallType,
        request_hash: str,
        *,
        sequence_index: int = 0,
    ) -> Call | None:
        """Find a call by its request hash within a run.

        Used for replay mode to look up previously recorded calls by
        the hash of their request data.

        Args:
            run_id: Run ID to search within
            call_type: Type of call (llm, http, etc.)
            request_hash: SHA-256 hash of the canonical request data
            sequence_index: 0-based index for duplicate request hashes.
                When the same request is made multiple times in a run
                (e.g., retries, loops), use sequence_index to get the
                Nth occurrence (0=first, 1=second, etc.).

        Returns:
            Call model if found, None otherwise

        Note:
            Calls are ordered chronologically by created_at. The sequence_index
            parameter allows disambiguation when the same request was made
            multiple times (each returning a different response).
        """
        # Join to node_states to filter by run_id
        # NOTE: Use node_states.run_id directly (denormalized column) instead of
        # joining through nodes table. The nodes table has composite PK (node_id, run_id),
        # so joining on node_id alone would be ambiguous when node_id is reused across runs.
        query = (
            select(calls_table)
            .join(
                node_states_table,
                calls_table.c.state_id == node_states_table.c.state_id,
            )
            .where(node_states_table.c.run_id == run_id)
            .where(calls_table.c.call_type == call_type)
            .where(calls_table.c.request_hash == request_hash)
            .order_by(calls_table.c.created_at, calls_table.c.call_id)
            .limit(1)
            .offset(sequence_index)
        )
        row = self._ops.execute_fetchone(query)
        if row is None:
            return None
        # Keep occurrence numbering stable even when a call has no answer.
        match = self._call_loader.load(row)
        return None if match.status is CallStatus.SENT else match

    def _token_lineage_hash(
        self,
        token_id: str,
        run_id: str,
        row_id: str,
        *,
        evidence_cache: dict[str, _LineageEvidence] | None = None,
    ) -> str:
        """Normalize durable parent ordinals, never run-local token/group IDs.

        A fork/expansion's sole parent relation carries its member ordinal;
        joins carry ordered parent slots. Recursing preserves nested member
        identity even after a collector removes its open lineage frames.
        Unlike sink membership's retained lineage JSON, call matching only
        needs equality: hashing each level bounds shared-parent DAG evidence.
        """
        memo: dict[str, str] = {}
        visiting: set[str] = set()
        if evidence_cache is None:
            evidence_cache = {}

        def walk(current_id: str, depth: int) -> str:
            if current_id in visiting:
                raise AuditIntegrityError("cycle in call parent token lineage")
            if depth > MAX_LINEAGE_DEPTH:
                raise AuditIntegrityError("call parent token lineage exceeds depth bound")
            if current_id in memo:
                return memo[current_id]
            if len(memo) + len(visiting) >= MAX_LINEAGE_NODES_PER_MEMBER:
                raise AuditIntegrityError("call parent token lineage exceeds node bound")
            if current_id in evidence_cache:
                evidence = evidence_cache[current_id]
            else:
                token = self._ops.execute_fetchone(select(tokens_table).where(tokens_table.c.token_id == current_id))
                if token is None:
                    raise AuditIntegrityError("call parent token lineage has missing or cross-run/row token")
                raw_parents = self._ops.execute_fetchall(
                    select(token_parents_table)
                    .where(token_parents_table.c.token_id == current_id)
                    .order_by(token_parents_table.c.ordinal)
                    .limit(MAX_LINEAGE_PARENTS + 1)
                )
                has_frame = False
                if not raw_parents:
                    has_frame = (
                        self._ops.execute_fetchone(
                            select(token_lineage_frames_table.c.token_id)
                            .where(token_lineage_frames_table.c.token_id == current_id)
                            .limit(1)
                        )
                        is not None
                    )
                evidence = _LineageEvidence(
                    run_id=token.run_id,
                    row_id=token.row_id,
                    join_group_id=token.join_group_id,
                    parents=tuple(_LineageParent(parent.parent_token_id, parent.ordinal, parent.run_id) for parent in raw_parents),
                    has_frame=has_frame,
                )
                evidence_cache[current_id] = evidence
            if evidence.run_id != run_id or evidence.row_id != row_id:
                raise AuditIntegrityError("call parent token lineage has missing or cross-run/row token")
            parents = evidence.parents
            if len(parents) > MAX_LINEAGE_PARENTS:
                raise AuditIntegrityError("call parent token lineage exceeds parent bound")
            ordinals = [parent.ordinal for parent in parents]
            if any(parent.run_id != run_id for parent in parents) or any(type(ordinal) is not int or ordinal < 0 for ordinal in ordinals):
                raise AuditIntegrityError("call parent token lineage has invalid parent relation")
            if len(parents) > 1 and ordinals != list(range(len(parents))):
                raise AuditIntegrityError("call parent token lineage has non-dense parent ordinals")
            if len({parent.parent_token_id for parent in parents}) != len(parents):
                raise AuditIntegrityError("call parent token lineage repeats a parent")
            if not parents and (evidence.join_group_id is not None or evidence.has_frame):
                raise AuditIntegrityError("call parent token claims lineage without parent relations")
            visiting.add(current_id)
            identity = stable_hash([(parent.ordinal, walk(parent.parent_token_id, depth + 1)) for parent in parents])
            visiting.remove(current_id)
            memo[current_id] = identity
            return identity

        return walk(token_id, 0)

    def _source_parent_index(
        self,
        *,
        source_run_id: str,
        node_id: str,
        step_index: int,
        source_node_id: str,
        source_row_index: int,
    ) -> _SourceAttempts:
        """Index every matching source parent before considering call fields.

        Only the attempts of a token's last claim at the node count. An earlier
        claim lost the row, so what it recorded decided nothing and this run
        does not repeat it.

        A completed run's audit rows cannot change through repository writes.
        For a still-running source (used by direct repository callers), build
        afresh so subsequent writes remain visible. The small LRU also keeps
        unrelated source rows from accumulating for the repository's lifetime.
        """
        key = (source_run_id, node_id, step_index, source_node_id, source_row_index)
        run = self._ops.execute_fetchone(select(runs_table.c.status, runs_table.c.completed_at).where(runs_table.c.run_id == source_run_id))
        completed = (
            run is not None
            and run.status
            in {
                RunStatus.COMPLETED.value,
                RunStatus.COMPLETED_WITH_FAILURES.value,
                RunStatus.EMPTY.value,
            }
            and run.completed_at is not None
        )
        pending: Future[_SourceAttempts] | None = None
        build_here = True
        if completed:
            with self._source_parent_index_lock:
                if key in self._source_parent_indices:
                    self._source_parent_indices.move_to_end(key)
                    return self._source_parent_indices[key]
                if key in self._source_parent_builds:
                    pending = self._source_parent_builds[key]
                    build_here = False
                else:
                    pending = Future()
                    self._source_parent_builds[key] = pending
            if not build_here:
                return pending.result()

        try:
            parent_query = (
                select(
                    node_states_table.c.state_id,
                    node_states_table.c.token_id,
                    tokens_table.c.row_id,
                    node_states_table.c.attempt,
                    node_states_table.c.claim_first_attempt,
                )
                .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(
                    node_states_table.c.run_id == source_run_id,
                    node_states_table.c.node_id == node_id,
                    node_states_table.c.step_index == step_index,
                    rows_table.c.source_node_id == source_node_id,
                    rows_table.c.source_row_index == source_row_index,
                    rows_table.c.run_id == source_run_id,
                )
                .order_by(node_states_table.c.token_id, node_states_table.c.attempt)
            )
            source_parents = self._ops.execute_fetchall(parent_query)
            evidence_cache: dict[str, _LineageEvidence] = {}
            token_hashes = {
                parent.token_id: self._token_lineage_hash(parent.token_id, source_run_id, parent.row_id, evidence_cache=evidence_cache)
                for parent in {parent.token_id: parent for parent in source_parents}.values()
            }
            last_claims: dict[str, int] = {}
            for parent in source_parents:
                if parent.token_id in last_claims and parent.claim_first_attempt < last_claims[parent.token_id]:
                    raise AuditIntegrityError(
                        f"Attempt {parent.attempt + 1} of row {source_row_index} at node {node_id} belongs to an earlier claim than the one before it"
                    )
                last_claims[parent.token_id] = parent.claim_first_attempt
            attempts: dict[str, dict[int, str]] = {}
            for parent in source_parents:
                if parent.claim_first_attempt == last_claims[parent.token_id]:
                    attempts.setdefault(parent.token_id, {})[parent.attempt - parent.claim_first_attempt] = parent.state_id
            grouped: dict[str, list[Mapping[int, str]]] = {}
            for token_id, by_position in attempts.items():
                grouped.setdefault(token_hashes[token_id], []).append(by_position)
            index = {lineage: tuple(tokens) for lineage, tokens in grouped.items()}
        except BaseException as exc:
            if pending is not None:
                pending.set_exception(exc)
                with self._source_parent_index_lock:
                    self._source_parent_builds.pop(key)
            raise
        if completed:
            with self._source_parent_index_lock:
                self._source_parent_indices[key] = index
                if len(self._source_parent_indices) > self._source_parent_index_limit:
                    self._source_parent_indices.popitem(last=False)
            if pending is not None:
                pending.set_result(index)
                with self._source_parent_index_lock:
                    self._source_parent_builds.pop(key)
        return index

    def list_source_calls_for_current_parent(
        self,
        *,
        source_run_id: str,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
        call_index: int | None = None,
    ) -> list[Call]:
        """List source calls bound to the current parent identity.

        State calls bind to the node, source row, stable token lineage,
        step and position of the attempt in its claim. Operation calls bind to node and operation type,
        and a runtime preflight to the one of the last start. Another repeated
        operation with identical request/index is ambiguous and must be refused rather than selected by timestamp order.
        """
        if (current_state_id is None) == (current_operation_id is None):
            raise ValueError("exactly one current call parent is required")
        if current_state_id is not None:
            current = self._ops.execute_fetchone(
                select(
                    node_states_table.c.token_id,
                    node_states_table.c.run_id,
                    tokens_table.c.row_id,
                    node_states_table.c.node_id,
                    node_states_table.c.step_index,
                    node_states_table.c.attempt,
                    node_states_table.c.claim_first_attempt,
                    rows_table.c.source_node_id,
                    rows_table.c.source_row_index,
                    rows_table.c.run_id.label("row_run_id"),
                )
                .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(node_states_table.c.state_id == current_state_id)
            )
            if current is None:
                raise AuditIntegrityError("current state is missing for call replay lookup")
            if current.row_run_id != current.run_id:
                raise AuditIntegrityError("current call parent has a cross-run source row")
            current_lineage = self._token_lineage_hash(current.token_id, current.run_id, current.row_id)
            source_index = self._source_parent_index(
                source_run_id=source_run_id,
                node_id=current.node_id,
                step_index=current.step_index,
                source_node_id=current.source_node_id,
                source_row_index=current.source_row_index,
            )
            position = current.attempt - current.claim_first_attempt
            matching_parents = [
                by_position[position]
                for by_position in (source_index[current_lineage] if current_lineage in source_index else ())
                if position in by_position
            ]
            # Identity is a property of the parent, independent of whether its
            # calls have the requested type, request hash or local index.
            if len(matching_parents) > 1:
                raise AuditIntegrityError("ambiguous source call parent token lineage")
            if not matching_parents:
                return []
            query = select(calls_table).where(calls_table.c.state_id == matching_parents[0])
        else:
            current = self._ops.execute_fetchone(
                select(
                    operations_table.c.node_id,
                    operations_table.c.operation_type,
                    operations_table.c.input_data_hash,
                    operations_table.c.occurrence_index,
                ).where(operations_table.c.operation_id == current_operation_id)
            )
            if current is None:
                raise AuditIntegrityError("current operation is missing for call replay lookup")
            query = (
                select(calls_table)
                .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
                .where(
                    operations_table.c.run_id == source_run_id,
                    operations_table.c.node_id == current.node_id,
                    operations_table.c.operation_type == current.operation_type,
                    operations_table.c.input_data_hash == current.input_data_hash,
                )
            )
            if current.operation_type == "source_load" and current.occurrence_index is not None:
                query = query.where(operations_table.c.occurrence_index == current.occurrence_index)
            elif current.operation_type == "runtime_preflight":
                # Each start of the audited run made its own. The one that no later start repeated counts.
                query = query.where(~_preflight_was_repeated())
        query = query.where(calls_table.c.call_type == call_type)
        if call_index is not None:
            query = query.where(calls_table.c.call_index == call_index)
        candidates = self._ops.execute_fetchall(query.order_by(calls_table.c.call_index, calls_table.c.call_id))
        return [self._call_loader.load(row) for row in candidates]

    def source_state_id_for_current_state(self, *, source_run_id: str, current_state_id: str) -> str:
        """Match a row's source state without requiring an external call."""
        current = self._ops.execute_fetchone(
            select(
                node_states_table.c.token_id,
                node_states_table.c.run_id,
                tokens_table.c.row_id,
                node_states_table.c.node_id,
                node_states_table.c.step_index,
                node_states_table.c.attempt,
                node_states_table.c.claim_first_attempt,
                rows_table.c.source_node_id,
                rows_table.c.source_row_index,
                rows_table.c.run_id.label("row_run_id"),
            )
            .join(tokens_table, node_states_table.c.token_id == tokens_table.c.token_id)
            .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
            .where(node_states_table.c.state_id == current_state_id)
        )
        if current is None or current.row_run_id != current.run_id:
            raise AuditIntegrityError("current state is missing or cross-run for source state lookup")
        lineage = self._token_lineage_hash(current.token_id, current.run_id, current.row_id)
        index = self._source_parent_index(
            source_run_id=source_run_id,
            node_id=current.node_id,
            step_index=current.step_index,
            source_node_id=current.source_node_id,
            source_row_index=current.source_row_index,
        )
        matches = index[lineage] if lineage in index else ()
        if len(matches) != 1:
            raise AuditIntegrityError("source row state is missing or ambiguous for replay")
        (by_position,) = matches
        position = current.attempt - current.claim_first_attempt
        if position not in by_position:
            recorded = ", ".join(str(number + 1) for number in sorted(by_position))
            raise AuditIntegrityError(
                f"This run started attempt {position + 1} of row {current.source_row_index} at node {current.node_id}; "
                f"the audited run recorded only: {recorded}"
            )
        return by_position[position]

    def superseded_call_ids(self, *, run_id: str) -> frozenset[str]:
        """The calls that a later start or claim of the run made again.

        For a row these are the calls of attempts whose claim lost the row. The
        later claim began at the same node, or it began before it and did that
        piece of work again, took another route or ended the row on the way.
        After a lost claim all further work of the row begins above every
        recorded attempt, so it supersedes the lost claim too. The attempts of
        a node where rows wait for others have their own numbers: that node was
        not lost with a claim before it, and when its state was made again, the
        work behind it can still begin at attempt 0 in another process.

        A resumed run also checks its services again, so an earlier check does
        not count once a later start completed the same one.
        """
        later = node_states_table.alias("later")
        # Another piece of work of the row, which began behind the later claim's node and not behind this one.
        begun_between = exists().where(
            token_work_items_table.c.run_id == later.c.run_id,
            token_work_items_table.c.token_id == later.c.token_id,
            token_work_items_table.c.step_index > later.c.step_index,
            token_work_items_table.c.step_index <= node_states_table.c.step_index,
        )
        checks = (
            select(calls_table.c.call_id)
            .join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id)
            .where(
                operations_table.c.run_id == run_id,
                operations_table.c.operation_type == "runtime_preflight",
                _preflight_was_repeated(),
            )
        )
        rows = self._ops.execute_fetchall(
            select(calls_table.c.call_id)
            .select_from(later)
            .join(
                node_states_table,
                and_(
                    node_states_table.c.token_id == later.c.token_id,
                    node_states_table.c.step_index >= later.c.step_index,
                    node_states_table.c.claim_first_attempt < later.c.claim_first_attempt,
                ),
            )
            .join(
                nodes_table,
                and_(nodes_table.c.node_id == node_states_table.c.node_id, nodes_table.c.run_id == node_states_table.c.run_id),
            )
            .join(calls_table, calls_table.c.state_id == node_states_table.c.state_id)
            .where(
                later.c.run_id == run_id,
                later.c.claim_first_attempt > 0,
                or_(
                    node_states_table.c.step_index == later.c.step_index,
                    and_(nodes_table.c.node_type == NodeType.TRANSFORM.value, ~begun_between),
                ),
            )
            .union(checks)
        )
        return frozenset(row.call_id for row in rows)

    def find_call_for_current_parent(
        self,
        *,
        source_run_id: str,
        call_type: CallType,
        request_hash: str | None,
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> Call | None:
        """Find an exact parent-local occurrence without a timestamp offset."""
        if type(current_call_index) is not int or current_call_index < 0:
            raise ValueError("current_call_index must be a nonnegative integer")
        candidates = [
            call
            for call in self.list_source_calls_for_current_parent(
                source_run_id=source_run_id,
                call_type=call_type,
                current_state_id=current_state_id,
                current_operation_id=current_operation_id,
                call_index=current_call_index,
            )
            if call.status is not CallStatus.SENT
            and call.call_index == current_call_index
            and (request_hash is None or call.request_hash == request_hash)
        ]
        if len(candidates) > 1:
            raise AuditIntegrityError("ambiguous source call for exact parent-local occurrence")
        return candidates[0] if candidates else None

    def _require_call_role(self, call_id: str, ref: str, field: Literal["request_ref", "response_ref"]) -> str | None:
        """Check the exact owner and field before reading the file."""
        store = self._payload_store
        if not isinstance(store, RunPayloadStore | DiagnosticPayloadStore):
            return None
        if store.db.engine is not self._db.engine:
            raise AuditIntegrityError("Call payload store does not match this database")
        require_no_active_transaction(self._db.engine)
        with self._db.read_only_connection() as conn:
            source = self._call_run_on(conn, call_id, require_outcome=False)
            if source is None:
                raise AuditIntegrityError("Missing call during publication check")
            prefix = site_prefix(run_id=source[0], table="calls", durable_key=call_id)
            require_direct_on(conn, store, prefix, field, ref, owner_id=source[0])
            return source[0]

    def get_call_request_data(self, call_id: str) -> CallDataResult:
        """Retrieve an archived request object and prove it matches its hash."""
        row = self._ops.execute_fetchone(select(calls_table).where(calls_table.c.call_id == call_id))
        if row is None:
            return CallDataResult(state=CallDataState.CALL_NOT_FOUND, data=None)
        if row.request_ref is None:
            return CallDataResult(state=CallDataState.HASH_ONLY, data=None)
        if self._payload_store is None:
            return CallDataResult(state=CallDataState.STORE_NOT_CONFIGURED, data=None)
        try:
            if row.request_ref != row.request_hash:
                raise AuditIntegrityError("Call request ref differs from its hash")
            self._require_call_role(call_id, row.request_ref, "request_ref")
            payload_bytes = self._payload_store.retrieve(row.request_ref)
        except (PayloadNotFoundError, MissingPayloadError):
            return CallDataResult(state=CallDataState.MISSING, data=None)
        except (PayloadIntegrityError, PayloadLedgerError, OSError) as exc:
            if isinstance(exc, PayloadUnavailableError) and exc.unseen_digest is not None:
                # Storage has not shown the file yet. That is no statement about the recorded bytes.
                raise
            raise AuditIntegrityError(f"Call request payload retrieval failed for call_id={call_id}") from exc
        try:
            decoded = canonical_json_loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuditIntegrityError(f"Corrupt call request payload for call_id={call_id}") from exc
        if type(decoded) is not dict:
            raise AuditIntegrityError(f"Call request payload is not a JSON object for call_id={call_id}")
        if hashlib.sha256(payload_bytes).hexdigest() != row.request_hash:
            raise AuditIntegrityError(f"Call request payload hash mismatch for call_id={call_id}")
        return CallDataResult(state=CallDataState.AVAILABLE, data=decoded)

    def get_call_response_data(self, call_id: str) -> CallDataResult:
        """Retrieve the response data for a call with explicit state.

        Returns a CallDataResult with explicit state indicating why data
        may be unavailable. Callers match on state instead of guessing
        why the previous `None` return occurred.

        Args:
            call_id: The call ID to get response data for

        Returns:
            CallDataResult with state and data (if available)
        """
        # Get the call record first
        query = select(calls_table).where(calls_table.c.call_id == call_id)
        row = self._ops.execute_fetchone(query)

        if row is None:
            return CallDataResult(state=CallDataState.CALL_NOT_FOUND, data=None)

        if row.response_ref is None:
            if row.response_hash is not None:
                return CallDataResult(state=CallDataState.HASH_ONLY, data=None)
            return CallDataResult(state=CallDataState.NEVER_STORED, data=None)

        if self._payload_store is None:
            return CallDataResult(state=CallDataState.STORE_NOT_CONFIGURED, data=None)

        # Report absence separately from temporary visibility and integrity failures.
        try:
            if row.response_ref != row.response_hash:
                raise AuditIntegrityError("Call response ref differs from its hash")
            owner = self._require_call_role(call_id, row.response_ref, "response_ref")
            payload_bytes = self._payload_store.retrieve(row.response_ref)
        except (PayloadNotFoundError, MissingPayloadError):
            return CallDataResult(state=CallDataState.MISSING, data=None)
        except (PayloadIntegrityError, PayloadLedgerError) as e:
            if isinstance(e, PayloadUnavailableError) and e.unseen_digest is not None:
                raise
            raise AuditIntegrityError(f"Payload integrity check failed for call_id={call_id} (ref={row.response_ref}): {e}") from e
        except OSError as e:
            logger.warning(
                "call_response_payload_retrieval_failed",
                call_id=call_id,
                response_ref=row.response_ref,
                error_type=type(e).__name__,
                exc_info=True,
            )
            raise AuditIntegrityError(f"Payload retrieval failed for call_id={call_id}: reason=payload_store_os_error") from e

        # Everything below is Tier 1: our data, crash on anomaly
        try:
            decoded = canonical_json_loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise AuditIntegrityError(f"Corrupt call response payload for call_id={call_id} (ref={row.response_ref}): {e}") from e
        if type(decoded) is not dict:
            raise AuditIntegrityError(
                f"Corrupt call response payload for call_id={call_id} (ref={row.response_ref}): "
                f"expected JSON object, got {type(decoded).__name__}"
            )
        response_hash = row.response_hash
        if response_hash is None:
            raise AuditIntegrityError(f"Call response payload ref without response hash for call_id={call_id} (ref={row.response_ref})")
        decoded_hash = hashlib.sha256(payload_bytes).hexdigest()
        if decoded_hash != response_hash:
            raise AuditIntegrityError(f"Call response payload hash mismatch for call_id={call_id} (ref={row.response_ref})")
        store = self._payload_store
        if isinstance(store, RunPayloadStore) and owner == store.run_id:
            pages = None
            if row.state_id is not None and row.call_type == CallType.FILESYSTEM.value and row.status == CallStatus.SUCCESS.value:
                pages = self._pdf_pages(store, row.state_id, call_id, decoded, response_ref=row.response_ref, response_hash=response_hash)
            if row.request_ref is not None and row.request_ref != row.request_hash:
                raise AuditIntegrityError("Call request ref differs from its hash")
            prefix = site_prefix(run_id=owner, table="calls", durable_key=call_id)
            fields = tuple(
                (name, ref) for name, ref in (("request_ref", row.request_ref), ("response_ref", row.response_ref)) if ref is not None
            )
            facts = site_uses(
                namespace=store.binding.namespace,
                run_id=owner,
                prefix=prefix,
                direct=fields,
                manifest=DependencyManifest() if pages is None else pages.manifest,
            )
            with self._db.read_only_connection() as conn:
                require_sites_on(conn, namespace=store.binding.namespace, run_id=owner, prefixes=(prefix,), facts=facts)
            if pages is not None:
                store.verify(pages.manifest.digests)
        return CallDataResult(state=CallDataState.AVAILABLE, data=decoded)
