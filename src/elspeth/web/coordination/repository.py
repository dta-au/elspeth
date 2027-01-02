"""Persistent PostgreSQL session-operation authority.

The repository owns every transaction it opens.  Its public methods exchange
only immutable records/operation contexts, never SQLAlchemy engines or
connections.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, final, get_args
from uuid import UUID, uuid4

import structlog
from pydantic import JsonValue
from sqlalchemy import ColumnElement, Connection, Engine, Row, and_, case, delete, func, insert, select, update
from sqlalchemy.engine import Dialect, RowMapping
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from elspeth.contracts.auth import AuthProviderType
from elspeth.contracts.blobs import (
    BLOB_CREATORS,
    BLOB_RUN_LINK_DIRECTIONS,
    BLOB_STATUSES,
    STORAGE_MIME_TYPES,
    BlobActiveRunError,
    BlobAtomicDeletionObligation,
    BlobCreationObligation,
    BlobDeletionPlan,
    BlobForkPlanEntry,
    BlobInProgressForkError,
    BlobMutationObservation,
    BlobPendingProposalError,
    BlobRecord,
    BlobReplacementPlan,
    BlobRunLinkDirection,
    BlobRunLinkRecord,
    BlobStateError,
    blob_record_snapshot_hash,
    fork_blob_id,
    names_same_blob,
)
from elspeth.contracts.blobs_inline import ResolvedBlobContent
from elspeth.contracts.chargeable_admission import (
    AdmissionRefusalReason,
    ChargeableAdmissionDecision,
    ChargeableAdmissionPolicy,
    ChargeableOperation,
)
from elspeth.contracts.composer_effect_receipts import (
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectOrigin,
    EffectResultSnapshot,
    ProposalAcceptance,
)
from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationEventRecord,
    InterpretationKind,
    InterpretationSource,
    InterpretationSurfaceOrigin,
)
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze, deep_thaw
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.core.landscape.database import sqlite_result_code
from elspeth.web.composer_metadata import read_composer_metadata
from elspeth.web.coordination import mutation_connection_registry as _mutation_connection_registry
from elspeth.web.coordination.approval_authority import (
    ApprovalGateInputs,
    ApprovalSupersession,
    RepositoryApprovalAuthority,
    evaluate_approval_gate,
    refuse_unrecorded_approval_supersession,
    supersede_open_approvals,
)
from elspeth.web.coordination.chargeable_admission_authority import RepositoryChargeableAdmissionAuthority
from elspeth.web.coordination.composer_operation_authority import (
    get_composer_operation_for_start_on_connection,
    require_composer_operation_mutation_on_connection,
    start_composer_operation_on_connection,
)
from elspeth.web.coordination.contracts import (
    ArchiveDeleteReconciliation,
    ArchiveManifestRelation,
    CancellationSource,
    CloseReleaseOutcome,
    FenceLossReason,
    RecoveryRequiredReason,
    RunSagaState,
    SessionOperationContext,
    SessionOperationFence,
    SessionOperationFenceLost,
    SessionOperationKind,
)
from elspeth.web.coordination.database_clock import database_now as sessions_database_now
from elspeth.web.coordination.mutation_connection_registry import (
    _register_mutation_connection,
    _resolve_mutation_connection,
    _unregister_mutation_connection,
)
from elspeth.web.coordination.quota_authority import (
    QuotaExceeded,
    RepositoryQuotaAuthority,
    refuse_unrecorded_quota_exceeded,
    session_storage_bytes_on_connection,
)
from elspeth.web.coordination.run_start_permit_authority import RepositoryRunStartPermitAuthority
from elspeth.web.coordination.upkeep_engine import LeaseUpkeepSiblingRefusal, LeaseUpkeepSiblingRefused
from elspeth.web.sessions.composer_effect_receipts import (
    insert_composer_effect_receipt,
    normalize_untyped_chat_tool_calls,
    validate_blob_creation_origin,
    validate_effect_origin,
)
from elspeth.web.sessions.composer_operation_preconditions import check_composer_operation_preconditions_on_connection
from elspeth.web.sessions.composer_operations import (
    ComposerOperationClaim,
    ComposerOperationError,
    ComposerOperationFenceLost,
    ComposerOperationPreconditionRefused,
)
from elspeth.web.sessions.converters import pipeline_dict_from_record
from elspeth.web.sessions.current_state import current_state_id as selected_state_id
from elspeth.web.sessions.current_state import in_composer_turn, publish_state
from elspeth.web.sessions.locking import locked_session_transaction, process_session_lock, transaction_session_lock
from elspeth.web.sessions.models import (
    approvals_table,
    blob_deletion_cleanups_table,
    blob_inline_resolutions_table,
    blob_replacement_cleanups_table,
    blob_run_links_table,
    blobs_table,
    chat_messages_table,
    composer_completion_events_table,
    composition_proposals_table,
    composition_rejection_events_table,
    composition_states_table,
    interpretation_events_table,
    library_entries_table,
    output_storage_reservations_table,
    prompt_review_snapshots_table,
    proposal_blob_effect_receipts_table,
    proposal_events_table,
    quota_provider_attempts_table,
    review_attestations_table,
    review_requests_table,
    run_events_table,
    run_execution_inputs_table,
    runs_table,
    session_operation_fences_table,
    session_operation_receipts_table,
    session_read_admissions_table,
    sessions_table,
    token_usage_ledger_table,
    web_instances_table,
)
from elspeth.web.sessions.proposal_blob_effects import BlobSnapshotPayload, blob_record_snapshot_payload, proposal_blob_arguments_hash
from elspeth.web.sessions.proposal_blob_refs import pending_proposal_reference_id
from elspeth.web.sessions.protocol import (
    LEGAL_RUN_TRANSITIONS,
    OPERATOR_COMPLETION_RUN_STATUS_VALUES,
    SESSION_RUN_EVENT_TYPE_VALUES,
    SESSION_RUN_STATUS_VALUES,
    SESSION_TERMINAL_RUN_STATUS_VALUES,
    ChatMessageRecord,
    CompositionStateRecord,
    IllegalRunTransitionError,
    OperationReceiptFence,
    PendingInterpretationCreationResult,
    PendingInterpretationPolicy,
    RecoverySettlementSupersededError,
    RunAlreadyActiveError,
    RunEventRecord,
    RunRecord,
    RunStartPermitRecord,
    SessionArchiveDisposition,
    SessionCompositionStateCreation,
    SessionForkAuthority,
    SessionForkChildCreation,
    SessionForkChildMessageCreation,
    SessionForkChildMutations,
    SessionForkChildStateCreation,
    SessionForkCreationTransaction,
    SessionForkParentAuthority,
    SessionForkParentReceiptMutations,
    SessionNotFoundError,
    SessionOperationBlobMutations,
    SessionOperationCompositionMutations,
    SessionOperationInterpretationMutations,
    SessionOperationMutationTransaction,
    SessionOperationRunMutations,
    SessionOperationSessionMutations,
    SessionPendingInterpretationCommand,
    SessionPendingInterpretationDecision,
    SessionPendingInterpretationSiteSnapshot,
    SessionPendingInterpretationSnapshot,
    SessionPendingInterpretationValidator,
    SessionReceiptInProgressError,
    SessionRecord,
    SessionRunEventType,
    SessionRunStatus,
    StaleComposeStateError,
    decode_stored_composition_validation_errors,
    serialize_composition_validation_errors,
)
from elspeth.web.sessions.shared_imports import ImportRecord, attach_import_on
from elspeth.web.sessions.state_envelope import envelope_state_column, unwrap_state_column

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from elspeth.web.execution.envelope import RunExecutionInput
    from elspeth.web.sessions.inline_blob_preflight import SessionInlineBlobSnapshot
    from elspeth.web.sessions.prompt_file_review import PromptReviewSnapshot

slog = structlog.get_logger()

_MAX_SESSION_ID_COLLISION_ATTEMPTS = 8
_MUTATION_CONNECTION_REGISTRY = _mutation_connection_registry._MUTATION_CONNECTION_REGISTRY


class _ForkMutationConnectionResolver(Protocol):
    def __call__(
        self,
        connection_token: str,
        *,
        parent_session_id: str,
        child_session_id: str,
    ) -> Connection: ...


def _build_fork_mutation_connection_controls() -> tuple[
    Callable[[Connection, SessionForkAuthority], str],
    _ForkMutationConnectionResolver,
    Callable[[str], None],
    Callable[[], int],
]:
    registered_pairs: dict[str, tuple[str, str]] = {}
    registry_lock = RLock()

    def register_authorized_fork_mutation_connection(
        connection: Connection,
        fork_authority: SessionForkAuthority,
    ) -> str:
        parent_session_id = fork_authority.parent.parent_context.fence.session_id
        child_session_id = fork_authority.child_context.fence.session_id
        _SessionOperationAuthorityRepository._require_active_locked_fork_pair(
            connection,
            parent_session_id=parent_session_id,
            child_session_id=child_session_id,
        )

        connection_token = _register_mutation_connection(connection)
        try:
            with registry_lock:
                if connection_token in registered_pairs:
                    raise AuditIntegrityError("fork mutation connection token is already registered")
                registered_pairs[connection_token] = (parent_session_id, child_session_id)
        except BaseException:
            _unregister_mutation_connection(connection_token)
            raise
        return connection_token

    def resolve_fork_mutation_connection(
        connection_token: str,
        *,
        parent_session_id: str,
        child_session_id: str,
    ) -> Connection:
        connection = _resolve_mutation_connection(connection_token)
        with registry_lock:
            bound = connection_token in registered_pairs and registered_pairs[connection_token] == (parent_session_id, child_session_id)
        if not bound:
            raise AuditIntegrityError("fork mutation token is not bound to the exact fork pair")
        return connection

    def unregister_fork_mutation_connection(connection_token: str) -> None:
        try:
            with registry_lock:
                try:
                    del registered_pairs[connection_token]
                except KeyError:
                    raise AuditIntegrityError("fork mutation connection revocation has no registered pair") from None
        finally:
            _unregister_mutation_connection(connection_token)

    def fork_mutation_pair_count() -> int:
        with registry_lock:
            return len(registered_pairs)

    return (
        register_authorized_fork_mutation_connection,
        resolve_fork_mutation_connection,
        unregister_fork_mutation_connection,
        fork_mutation_pair_count,
    )


(
    _register_authorized_fork_mutation_connection,
    _resolve_fork_mutation_connection,
    _unregister_fork_mutation_connection,
    _fork_mutation_pair_count,
) = _build_fork_mutation_connection_controls()
del _build_fork_mutation_connection_controls


def _new_session_id() -> UUID:
    return uuid4()


def _new_operation_id() -> str:
    return str(uuid4())


def _new_lease_token(*, owner_instance_id: str) -> str:
    token = secrets.token_urlsafe(32)
    while token == owner_instance_id:
        token = secrets.token_urlsafe(32)
    return token


@final
@dataclass(frozen=True, slots=True)
class OperationIdentity:
    """The operation id and lease token of one acquisition.

    An acquisition that may send its statement more than once makes its
    identity first and gives it to every try, so that a later try recognises
    the row an earlier one wrote when that one's answer did not arrive.
    """

    operation_id: str
    lease_token: str


def new_operation_identity(*, owner_instance_id: str) -> OperationIdentity:
    _validate_owner(owner_instance_id)
    return OperationIdentity(_new_operation_id(), _new_lease_token(owner_instance_id=owner_instance_id))


_EXECUTION_RELEASE_LOSS_ISSUER = object()


class CanonicalExecutionReleaseLoss(SessionOperationFenceLost):
    """Canonical release proved this exact EXECUTE context has a stale epoch."""

    def __init__(self, seal: object, context: SessionOperationContext) -> None:
        if (
            seal is not _EXECUTION_RELEASE_LOSS_ISSUER
            or type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.EXECUTE
        ):
            raise AuditIntegrityError("EXECUTE terminal loss lacks canonical release issuance")
        self.context = context
        super().__init__(FenceLossReason.STALE_EPOCH)


class SessionOperationConflictError(RuntimeError):
    """A live holder, or an owner that is not provably expired, blocks claim.

    ``session_of_ended_run_lease`` names the session when the row in the way is
    a run's lease that has run out while the server that holds it lives: that
    server's next recovery pass releases it.
    """

    active_run_detail = "A run is active in this session. Wait for it to finish or stop it, then try again."
    recovering_detail = "The last run in this session was interrupted and is being recovered. Try again shortly."

    def __init__(self, holder: SessionOperationKind | None = None, *, session_of_ended_run_lease: str | None = None) -> None:
        super().__init__("session operation is already active")
        self.holder = SessionOperationKind.EXECUTE if session_of_ended_run_lease is not None else holder
        detail = self.recovering_detail if session_of_ended_run_lease is not None else self.active_run_detail
        self.run_detail = detail if self.holder is SessionOperationKind.EXECUTE else None
        self.session_of_ended_run_lease = session_of_ended_run_lease


class SessionOperationRecordDamagedError(SessionOperationConflictError):
    """The session's stored lease record cannot be read: one of its values is not what this release writes.

    A relative of the conflict: the record is in the way of every operation
    in its session, and of that session only, until it is repaired by hand.
    Nothing waits for that, and the session's user is told of the damage.
    ``error_type`` names the class of the decoding error. Whatever meets the
    record, it is reported where it is read, once in this process for each
    session and cause.
    """

    def __init__(self, *, session_id: str, error_type: str) -> None:
        super().__init__()
        self.args = ("session operation record is damaged",)
        self.session_id = session_id
        self.error_type = error_type


def _stored_value_is_undecodable(error: Exception, dialect: Dialect) -> BaseException | None:
    """The decoding error of a read of lease rows, or ``None`` for any other error of that read.

    SQLite's driver reports a stored text that is no UTF-8 as an
    ``OperationalError`` without a result code of the library: that is an
    answer about a row, and no statement that got none. A PostgreSQL driver
    reports a stored time it cannot hand over as a data error of its own,
    without a code of the server: the server sent the row and no error.
    """
    if isinstance(error, (ValueError, TypeError)):
        return error
    cause = error.orig if isinstance(error, (OperationalError, DataError)) else None
    if isinstance(error, OperationalError) and isinstance(cause, sqlite3.Error) and sqlite_result_code(cause) == sqlite3.SQLITE_OK:
        return cause
    if (
        isinstance(error, DataError)
        and dialect.name == "postgresql"
        and isinstance(cause, dialect.loaded_dbapi.DataError)
        and cause.diag.sqlstate is None
    ):
        return error.orig
    return None


@contextmanager
def _lease_row_read(dialect: Dialect, session_id: str) -> Iterator[None]:
    """Around the read of one session's lease row: a stored value that cannot be decoded is that record's damage, and is typed here.

    Nothing but that one read and the look at what it returned goes inside: a
    statement that gets no answer and an error of this process's own code
    keep their way.
    """
    try:
        yield
    except Exception as error:
        damage = _stored_value_is_undecodable(error, dialect)
        if damage is None:
            raise
        _report_damaged_record(session_id, type(damage).__name__)
        raise SessionOperationRecordDamagedError(session_id=session_id, error_type=type(damage).__name__) from error


def _lease_row_as_written(row: Row[Any] | None) -> Row[Any] | None:
    """The row as it was read, where each of its values is of the type this release writes.

    A store can hand back a value of another type without an error (SQLite
    keeps what it is given). Such a value would fail at its first use, as an
    error of this process's own code. It is the record's damage, and is
    refused inside the read. Nothing is converted and nothing is guessed.
    """
    if row is None:
        return None
    texts = (row.session_id, row.operation_id, row.lease_token, row.operation_kind, row.owner_instance_id)
    times = (row.lease_expires_at,) if row.released_at is None else (row.lease_expires_at, row.released_at)
    if (
        any(type(text) is not str for text in texts)
        or type(row.operation_epoch) is not int
        or any(type(at) is not datetime for at in times)
    ):
        raise TypeError("a stored value of the lease record is of another type than this release writes")
    return row


# Damaged lease records this process has reported, by session and cause. The oldest is forgotten first.
_DAMAGED_RECORDS_REPORTED: dict[tuple[str, str], None] = {}
_DAMAGED_RECORDS_REMEMBERED = 10_000
_DAMAGED_RECORDS_LOCK = Lock()


def read_lease_row(conn: Connection, session_id: str, *, for_update: bool = False) -> Row[Any] | None:
    """One session's lease row for a reader outside the lease's own statements, through the same typed read."""
    statement = select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id)
    with _lease_row_read(conn.dialect, session_id):
        return _lease_row_as_written(conn.execute(statement.with_for_update() if for_update else statement).one_or_none())


def run_has_ended(conn: Connection, lease: Row[Any]) -> bool:
    """Admission and recovery bind the run to this session's exact fence epoch."""
    runs = runs_table.c
    query = select(runs.status).where(
        runs.session_id == lease.session_id, runs.owner_instance_id == lease.owner_instance_id, runs.owner_epoch == lease.operation_epoch
    )
    return conn.execute(query).scalar_one_or_none() in SESSION_TERMINAL_RUN_STATUS_VALUES


def _report_damaged_record(session_id: str, error_type: str) -> None:
    """Say once in this process, for each session and cause, that the session's lease record cannot be read.

    Nobody holds such a record, so work that is refused like work whose
    session is busy would otherwise say nothing: a sweep passes over it, a
    request is answered and a queued turn ends, each without a word here.
    """
    reported = (session_id, error_type)
    with _DAMAGED_RECORDS_LOCK:
        if reported in _DAMAGED_RECORDS_REPORTED:
            return
        _DAMAGED_RECORDS_REPORTED[reported] = None
        while len(_DAMAGED_RECORDS_REPORTED) > _DAMAGED_RECORDS_REMEMBERED:
            del _DAMAGED_RECORDS_REPORTED[next(iter(_DAMAGED_RECORDS_REPORTED))]
    slog.warning(
        "session_operation.lease_record_damaged",
        session_id=session_id,
        error_type=error_type,
        operator_action=(
            "look at this session's row in session_operation_fences: one of its stored values cannot be read; "
            "until it is repaired no work starts in this session, all other sessions go on"
        ),
    )


class SessionDerivedCustodyError(RuntimeError):
    """A derived parent is absent from the exact fenced session."""

    def __init__(self) -> None:
        super().__init__("session-scoped derived record is unavailable")


_BLOB_DELETION_OPERATION_KINDS = frozenset(
    {
        SessionOperationKind.ARCHIVE,
        SessionOperationKind.COMPOSE,
        SessionOperationKind.PROPOSAL,
    }
)
_BLOB_REPLACEMENT_OPERATION_KINDS = frozenset(
    {
        SessionOperationKind.COMPOSE,
        SessionOperationKind.PROPOSAL,
    }
)
_BLOB_CREATION_OPERATION_KINDS = frozenset(
    {
        SessionOperationKind.CREATE,
        SessionOperationKind.COMPOSE,
        SessionOperationKind.PROPOSAL,
    }
)
_BLOB_READ_OPERATION_KINDS = frozenset(
    {
        SessionOperationKind.ARCHIVE,
        SessionOperationKind.BLOB_READ,
        SessionOperationKind.COMPOSE,
        SessionOperationKind.CREATE,
        SessionOperationKind.EXECUTE,
        SessionOperationKind.PROPOSAL,
        SessionOperationKind.SESSION_FORK,
    }
)
_BLOB_DELETION_RECOVERY_OPERATION_KINDS = frozenset(
    {
        SessionOperationKind.ARCHIVE,
        SessionOperationKind.BLOB_READ,
        SessionOperationKind.COMPOSE,
        SessionOperationKind.CREATE,
        SessionOperationKind.EXECUTE,
        SessionOperationKind.PROPOSAL,
        SessionOperationKind.SESSION_FORK,
    }
)
# Recovery ledgers are READ by every custodian kind, but retiring or aborting a
# plan is a write: a shareable BLOB_READ admission (no fence row) must never
# hold it, so the writer set is the recovery set minus the read kind.
_BLOB_RECOVERY_WRITE_OPERATION_KINDS = _BLOB_DELETION_RECOVERY_OPERATION_KINDS - {SessionOperationKind.BLOB_READ}

_ACTIVE_RUN_COMPOSITION_COLUMNS = (
    runs_table.c.id.label("run_id"),
    composition_states_table.c.id.label("state_id"),
    composition_states_table.c.session_id.label("state_session_id"),
    composition_states_table.c.version.label("state_version"),
    composition_states_table.c.source,
    composition_states_table.c.sources,
    composition_states_table.c.nodes,
    composition_states_table.c.edges,
    composition_states_table.c.outputs,
    composition_states_table.c.metadata_,
    composition_states_table.c.is_valid,
    composition_states_table.c.validation_errors,
    composition_states_table.c.created_at,
    composition_states_table.c.derived_from_state_id,
    composition_states_table.c.composer_meta,
)


def _active_run_state_record(active_run: Any) -> CompositionStateRecord:
    """Project one active-run join row onto its exact composition-state record."""
    return CompositionStateRecord(
        id=UUID(str(active_run.state_id)),
        session_id=UUID(str(active_run.state_session_id)),
        version=active_run.state_version,
        source=active_run.source,
        sources=unwrap_state_column(active_run.sources),
        nodes=unwrap_state_column(active_run.nodes),
        edges=unwrap_state_column(active_run.edges),
        outputs=unwrap_state_column(active_run.outputs),
        metadata_=unwrap_state_column(active_run.metadata_),
        is_valid=bool(active_run.is_valid),
        validation_errors=decode_stored_composition_validation_errors(active_run.validation_errors),
        created_at=active_run.created_at,
        derived_from_state_id=(UUID(str(active_run.derived_from_state_id)) if active_run.derived_from_state_id is not None else None),
        composer_meta=read_composer_metadata(active_run.composer_meta),
    ).admitted()


def _option_value_references_blob(value: Any, blob_id: str, storage_path: str) -> bool:
    """Recursively inspect one plugin option value for blob identity markers.

    The vocabulary is the union the blob store's own walker recognises: an
    inline ``blob_ref`` marker, the ``blob_id`` custody key ``blob_rows``
    persists (elspeth-0c6a343921), and the legacy ``path``/``file`` storage
    path. This is the PostgreSQL multi-replica delete path's copy of that
    walker; it must never recognise less than its twin.

    Id values are compared by UUID identity through the contract's
    ``names_same_blob`` (the same helper the blob store's walker uses): the
    binding path accepts either hex case, so a spelling comparison read a
    bound blob as unbound on this delete path (elspeth-f123a7b3d2). A
    present-but-non-str id value is a non-match here, as on the twin.
    """
    if type(value) is dict:
        if "blob_ref" in value and type(value["blob_ref"]) is str and names_same_blob(value["blob_ref"], blob_id):
            return True
        if "blob_id" in value and type(value["blob_id"]) is str and names_same_blob(value["blob_id"], blob_id):
            return True
        if any(key in value and value[key] == storage_path for key in ("path", "file")):
            return True
        return any(_option_value_references_blob(child, blob_id, storage_path) for child in value.values())
    if type(value) is list:
        return any(_option_value_references_blob(child, blob_id, storage_path) for child in value)
    return False


def _options_reference_blob(options: Any, blob_id: str, storage_path: str, owner: str) -> bool:
    if type(options) is not dict:
        raise AuditIntegrityError(f"Tier 1: composition_states.{owner}.options is {type(options).__name__}, expected dict")
    return _option_value_references_blob(options, blob_id, storage_path)


def _composition_references_blob(composition_state: Any, blob_id: str, storage_path: str) -> bool:
    """Return whether canonical pipeline state retains exact blob identity."""
    if type(composition_state) is not dict:
        raise AuditIntegrityError(f"Tier 1: composition_states is {type(composition_state).__name__}, expected dict")

    if "sources" in composition_state:
        sources = composition_state["sources"]
        if sources is None:
            raise AuditIntegrityError("Tier 1: composition_states.sources is null, expected dict")
        if type(sources) is not dict:
            raise AuditIntegrityError(f"Tier 1: composition_states.sources is {type(sources).__name__}, expected dict")
        for source_name, source in sources.items():
            if type(source) is not dict:
                raise AuditIntegrityError(f"Tier 1: composition_states.sources[{source_name!r}] is {type(source).__name__}, expected dict")
            if _options_reference_blob(source["options"], blob_id, storage_path, f"sources[{source_name!r}]"):
                return True

    for collection_key in ("transforms", "gates", "aggregations", "coalesce", "collectors"):
        if collection_key not in composition_state:
            continue
        nodes = composition_state[collection_key]
        if type(nodes) is not list:
            raise AuditIntegrityError(f"Tier 1: composition_states.{collection_key} is {type(nodes).__name__}, expected list")
        for index, node in enumerate(nodes):
            if type(node) is not dict:
                raise AuditIntegrityError(f"Tier 1: composition_states.{collection_key}[{index}] is {type(node).__name__}, expected dict")
            if "options" in node and _options_reference_blob(node["options"], blob_id, storage_path, f"{collection_key}[{index}]"):
                return True

    if "sinks" not in composition_state:
        return False
    sinks = composition_state["sinks"]
    if type(sinks) is not dict:
        raise AuditIntegrityError(f"Tier 1: composition_states.sinks is {type(sinks).__name__}, expected dict")
    for sink_name, sink in sinks.items():
        if type(sink) is not dict:
            raise AuditIntegrityError(f"Tier 1: composition_states.sinks[{sink_name!r}] is {type(sink).__name__}, expected dict")
        if "options" in sink and _options_reference_blob(sink["options"], blob_id, storage_path, f"sinks[{sink_name!r}]"):
            return True
    return False


def _ensure_utc(value: object) -> datetime:
    """Normalise one exact datetime row value to UTC; anything else is a malformed row."""
    if not isinstance(value, datetime):
        raise AuditIntegrityError("expected a datetime row value")
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _composition_state_column(value: Any) -> Any:
    return envelope_state_column(value)


def _validate_owner(owner_instance_id: str) -> None:
    if type(owner_instance_id) is not str or not owner_instance_id.strip():
        raise ValueError("owner_instance_id must be a nonblank exact string")


def _validate_lease_seconds(lease_seconds: int) -> None:
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
        raise ValueError("lease_seconds must be an exact integer from 1 through 3600")


def _validate_kind(operation_kind: SessionOperationKind) -> None:
    if type(operation_kind) is not SessionOperationKind:
        raise ValueError("operation_kind must be a SessionOperationKind")


def _validate_context(context: SessionOperationContext) -> None:
    if type(context) is not SessionOperationContext:
        raise TypeError("context must be an exact SessionOperationContext")


def _validate_archive_manifest_identity(
    manifest_operation_id: UUID | str,
    manifest_operation_epoch: int,
) -> tuple[str, int]:
    if type(manifest_operation_id) is UUID:
        operation_id = str(manifest_operation_id)
    elif type(manifest_operation_id) is str:
        try:
            parsed_operation_id = UUID(manifest_operation_id)
        except ValueError as exc:
            raise ValueError("manifest_operation_id must be a canonical UUID") from exc
        if str(parsed_operation_id) != manifest_operation_id:
            raise ValueError("manifest_operation_id must be a canonical UUID")
        operation_id = manifest_operation_id
    else:
        raise TypeError("manifest_operation_id must be an exact UUID or canonical string")
    if type(manifest_operation_epoch) is not int or manifest_operation_epoch < 1:
        raise ValueError("manifest_operation_epoch must be a positive exact integer")
    return operation_id, manifest_operation_epoch


@final
class _RepositoryMutationState:
    """Shared private state for one short-lived fenced transaction."""

    __slots__ = (
        "_approval_supersession_recorder",
        "_connection_token",
        "_database_now",
        "_operation_context",
        "_quota_exceeded_recorder",
        "_session_id",
    )

    def __init__(
        self,
        connection: Connection,
        *,
        session_id: str,
        database_now: datetime,
        operation_context: SessionOperationContext | None = None,
        quota_exceeded_recorder: Callable[[QuotaExceeded], None] = refuse_unrecorded_quota_exceeded,
        approval_supersession_recorder: Callable[[ApprovalSupersession], None] = refuse_unrecorded_approval_supersession,
    ) -> None:
        self._connection_token = _register_mutation_connection(connection)
        self._session_id = session_id
        self._database_now = database_now
        self._operation_context = operation_context
        self._quota_exceeded_recorder = quota_exceeded_recorder
        self._approval_supersession_recorder = approval_supersession_recorder

    def _require_active(self) -> None:
        _resolve_mutation_connection(self._connection_token)

    def _close(self) -> None:
        _unregister_mutation_connection(self._connection_token)

    @staticmethod
    def _validate_uuid(value: UUID, *, field_name: str) -> None:
        if type(value) is not UUID:
            raise TypeError(f"{field_name} must be an exact UUID")

    def _require_run(self, run_id: UUID) -> Row[Any]:
        self._validate_uuid(run_id, field_name="run_id")
        row = (
            _resolve_mutation_connection(self._connection_token)
            .execute(
                select(runs_table)
                .where(
                    runs_table.c.id == str(run_id),
                    runs_table.c.session_id == self._session_id,
                )
                .with_for_update()
            )
            .one_or_none()
        )
        if row is None:
            raise SessionDerivedCustodyError
        return row

    def _require_blob(self, blob_id: UUID) -> Row[Any]:
        self._validate_uuid(blob_id, field_name="blob_id")
        row = (
            _resolve_mutation_connection(self._connection_token)
            .execute(
                select(blobs_table)
                .where(
                    blobs_table.c.id == str(blob_id),
                    blobs_table.c.session_id == self._session_id,
                )
                .with_for_update()
            )
            .one_or_none()
        )
        if row is None:
            raise SessionDerivedCustodyError
        return row


@final
class _RepositorySessionMutations:
    """Session-row capability bound to one private fenced transaction."""

    __slots__ = ("__state",)

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state

    def assess_chargeable_operation(
        self, *, policy: ChargeableAdmissionPolicy, operation: ChargeableOperation
    ) -> ChargeableAdmissionDecision:
        state = self.__state
        state._require_active()
        context = state._operation_context
        expected = SessionOperationKind.EXECUTE if operation is ChargeableOperation.RUN else SessionOperationKind.COMPOSE
        if type(operation) is not ChargeableOperation or context is None or context.operation_kind is not expected:
            raise AuditIntegrityError("Chargeable admission operation does not match session custody")
        return RepositoryChargeableAdmissionAuthority.assess(state._connection_token, session_id=state._session_id, policy=policy)

    def record_plugin_crash_breadcrumb(self) -> None:
        """Bump the bound session timestamp under exact COMPOSE authority."""
        state = self.__state
        state._require_active()
        context = state._operation_context
        if type(context) is not SessionOperationContext or context.operation_kind is not SessionOperationKind.COMPOSE:
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(sessions_table).where(sessions_table.c.id == state._session_id).values(updated_at=state._database_now)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def mark_session_updated(self, *, updated_at: datetime) -> None:
        """Bump the bound session's ``updated_at`` after this operation appended rows to it.

        COMPOSE or PROPOSAL over exactly the bound session (P4-D6 family A2a,
        elspeth-99949c96ca). The stamp is the caller's so every row of one
        settlement shares one clock; the live fence row is the enclosing
        mutation transaction's proof, the facet re-checks the operation's
        exact shape before the UPDATE.
        """
        state = self.__state
        state._require_active()
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind not in {SessionOperationKind.COMPOSE, SessionOperationKind.PROPOSAL}
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        if type(updated_at) is not datetime:
            raise TypeError("updated_at must be an exact datetime")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(sessions_table).where(sessions_table.c.id == state._session_id).values(updated_at=updated_at)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def record_composition_rejection(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        error_code: str | None,
        message: str,
        planner_payload: str,
        composition_state_id: str | None,
        created_at: datetime,
    ) -> None:
        """Persist one refused composer tool call's unredacted reason (elspeth-3e28029d2f).

        Written by ``persist_compose_turn`` alongside the turn's redacted tool
        row, under exact COMPOSE authority over the bound session, linked to
        the state current at rejection (a rejection commits no state of its
        own).
        """
        state = self.__state
        state._require_active()
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.COMPOSE
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        if type(created_at) is not datetime:
            raise TypeError("created_at must be an exact datetime")
        _resolve_mutation_connection(state._connection_token).execute(
            insert(composition_rejection_events_table).values(
                id=str(uuid4()),
                session_id=state._session_id,
                composition_state_id=composition_state_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                error_code=error_code,
                message=message,
                planner_payload=planner_payload,
                created_at=created_at,
            )
        )

    def set_title(self, *, title: str, updated_at: datetime) -> None:
        """Rename the bound session under exact COMPOSE custody (P4-D6 family A2b).

        The title route holds the same COMPOSE operation the other message
        writers hold; a missing session row is a custody error here (the
        service reports absence before it reaches this facet).
        """
        state = self.__state
        state._require_active()
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.COMPOSE
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        if type(title) is not str:
            raise TypeError("title must be an exact str")
        if type(updated_at) is not datetime:
            raise TypeError("updated_at must be an exact datetime")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(sessions_table).where(sessions_table.c.id == state._session_id).values(title=title, updated_at=updated_at)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def decide_and_soft_archive(
        self,
        *,
        archived_at: datetime,
    ) -> SessionArchiveDisposition:
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        if type(archived_at) is not datetime:
            raise TypeError("archived_at must be an exact datetime")
        archived_at = _ensure_utc(archived_at)
        session_id = state._session_id
        # The session's own receipt blocks archival only while its lease is
        # live, judged by the database clock as a receipt takeover judges it.
        # An expired one is an abandoned operation: it must not block deletion
        # forever, and it makes the archive soft below. An incoming fork stays
        # refused whatever its lease: its child is still staged, and settling a
        # retried fork would reactivate a child archived here.
        active_receipt_kind = connection.execute(
            select(session_operation_receipts_table.c.kind)
            .where(
                session_operation_receipts_table.c.session_id == session_id,
                session_operation_receipts_table.c.status == "in_progress",
                session_operation_receipts_table.c.lease_expires_at > state._database_now,
            )
            .order_by(session_operation_receipts_table.c.operation_id)
            .limit(1)
        ).scalar_one_or_none()
        if active_receipt_kind is not None:
            if active_receipt_kind not in {"session_fork", "state_revert"}:
                raise AuditIntegrityError("Tier 1: active ordinary operation receipt has an invalid kind")
            raise SessionReceiptInProgressError(session_id=UUID(session_id), kind=active_receipt_kind)
        incoming_active_fork = connection.execute(
            select(session_operation_receipts_table.c.operation_id)
            .where(
                session_operation_receipts_table.c.kind == "session_fork",
                session_operation_receipts_table.c.status == "in_progress",
                session_operation_receipts_table.c.result_session_id == session_id,
            )
            .limit(1)
        ).first()
        if incoming_active_fork is not None:
            raise SessionReceiptInProgressError(
                session_id=UUID(session_id),
                kind="session_fork",
            )
        durable_history_exists = bool(
            connection.execute(select(runs_table.c.id).where(runs_table.c.session_id == session_id).limit(1)).first()
            or connection.execute(
                select(composer_completion_events_table.c.id).where(composer_completion_events_table.c.session_id == session_id).limit(1)
            ).first()
            or connection.execute(
                select(session_operation_receipts_table.c.operation_id)
                .where(
                    session_operation_receipts_table.c.session_id == session_id,
                    session_operation_receipts_table.c.kind == "session_fork",
                    session_operation_receipts_table.c.status.in_(("completed", "failed")),
                )
                .limit(1)
            ).first()
            or connection.execute(
                select(session_operation_receipts_table.c.operation_id)
                .where(
                    session_operation_receipts_table.c.kind == "session_fork",
                    session_operation_receipts_table.c.status == "completed",
                    session_operation_receipts_table.c.result_session_id == session_id,
                )
                .limit(1)
            ).first()
            # The session's own expired in-progress receipt (live ones are
            # refused above) is an abandoned operation's record, and a fork's
            # names its staged child under a RESTRICT key: archive softly.
            or connection.execute(
                select(session_operation_receipts_table.c.operation_id)
                .where(
                    session_operation_receipts_table.c.session_id == session_id,
                    session_operation_receipts_table.c.status == "in_progress",
                )
                .limit(1)
            ).first()
            # Workflow governance (epoch 52, elspeth-07cd19ba73). Each of these
            # is an authority record about the session: someone was asked to
            # approve it, asked to review it, attested to it, or published it
            # to the shared library. Physically deleting a session that carries
            # any of them would destroy the evidence for a decision somebody
            # made — so their presence makes the archive a SOFT one, exactly as
            # a run or a completion event does.
            or connection.execute(select(approvals_table.c.approval_id).where(approvals_table.c.session_id == session_id).limit(1)).first()
            or connection.execute(
                select(review_requests_table.c.request_id).where(review_requests_table.c.session_id == session_id).limit(1)
            ).first()
            or connection.execute(
                select(review_attestations_table.c.attestation_id).where(review_attestations_table.c.session_id == session_id).limit(1)
            ).first()
            # Library entries point BACK at the session they were published
            # from, so the join column differs from the four above.
            or connection.execute(
                select(library_entries_table.c.entry_id).where(library_entries_table.c.published_from_session_id == session_id).limit(1)
            ).first()
            # Usage must survive archival so deleting a session cannot reset
            # its owner's daily quota. Soft archival still hides the session.
            or connection.execute(
                select(token_usage_ledger_table.c.entry_id).where(token_usage_ledger_table.c.session_id == session_id).limit(1)
            ).first()
            or connection.execute(
                select(quota_provider_attempts_table.c.attempt_id).where(quota_provider_attempts_table.c.session_id == session_id).limit(1)
            ).first()
        )
        if not durable_history_exists:
            return SessionArchiveDisposition.PHYSICAL_DELETE
        result = connection.execute(
            update(sessions_table).where(sessions_table.c.id == session_id).values(archived_at=archived_at, updated_at=archived_at)
        )
        if result.rowcount != 1:
            raise SessionNotFoundError(UUID(session_id))
        return SessionArchiveDisposition.SOFT_ARCHIVED


@final
class _RepositoryCompositionStateMutations:
    """COMPOSE-only immutable checkpoint appends under exact session custody."""

    __slots__ = ("__state",)

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state

    def append_state(
        self,
        creation: SessionCompositionStateCreation,
    ) -> CompositionStateRecord:
        state = self.__state
        state._require_active()
        if type(creation) is not SessionCompositionStateCreation:
            raise TypeError("composition state creation must be exact")
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.COMPOSE
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)

        connection = _resolve_mutation_connection(state._connection_token)
        if creation.expected_head is not None:
            head = connection.execute(
                select(composition_states_table.c.id)
                .where(composition_states_table.c.session_id == state._session_id)
                .where(composition_states_table.c.id == selected_state_id(state._session_id, context))
                .limit(1)
                .with_for_update()
            ).scalar_one_or_none()
            if (UUID(head) if head is not None else None) != creation.expected_head.state_id:
                raise StaleComposeStateError("The session head changed before this composition state was saved")
        derived_from_state_id = creation.derived_from_state_id
        if derived_from_state_id is not None:
            predecessor = connection.execute(
                select(composition_states_table.c.id)
                .where(
                    composition_states_table.c.id == str(derived_from_state_id),
                    composition_states_table.c.session_id == state._session_id,
                )
                .with_for_update()
            ).one_or_none()
            if predecessor is None:
                raise SessionDerivedCustodyError

        version = int(
            connection.execute(
                select(func.coalesce(func.max(composition_states_table.c.version), 0) + 1).where(
                    composition_states_table.c.session_id == state._session_id
                )
            ).scalar_one()
        )
        data = creation.data
        connection.execute(
            insert(composition_states_table).values(
                id=str(creation.id),
                session_id=state._session_id,
                version=version,
                source=None,
                sources=_composition_state_column(data.sources),
                nodes=_composition_state_column(data.nodes),
                edges=_composition_state_column(data.edges),
                outputs=_composition_state_column(data.outputs),
                metadata_=_composition_state_column(data.metadata_),
                is_valid=data.is_valid,
                validation_errors=serialize_composition_validation_errors(data.validation_errors),
                composer_meta=_composition_state_column(data.composer_meta),
                creator_operation_id=context.fence.operation_id,
                derived_from_state_id=(str(derived_from_state_id) if derived_from_state_id is not None else None),
                provenance=creation.provenance,
                created_at=creation.created_at,
            )
        )
        record = CompositionStateRecord(
            id=creation.id,
            session_id=UUID(state._session_id),
            version=version,
            source=None,
            sources=data.sources,
            nodes=data.nodes,
            edges=data.edges,
            outputs=data.outputs,
            metadata_=data.metadata_,
            is_valid=data.is_valid,
            validation_errors=data.validation_errors,
            created_at=creation.created_at,
            derived_from_state_id=derived_from_state_id,
            composer_meta=data.composer_meta,
        )
        if in_composer_turn(connection, context):
            return record
        publish_state(connection, state._session_id, str(record.id))
        # The locked session head owns supersession authority, so a head that
        # extinguishes a review site must retire that review in THIS
        # transaction. ``SessionServiceImpl._insert_composition_state`` runs the
        # same sweep; both writers share one implementation so an append
        # through the operation authority cannot leave the zombie card
        # ``elspeth-d73139155a`` exists to retire.
        from elspeth.web.sessions.dead_site_supersession import supersede_dead_site_pending_interpretation_events

        supersede_dead_site_pending_interpretation_events(
            connection,
            session_id=state._session_id,
            build_state_record=lambda: record,
            now=state._database_now,
        )
        supersede_open_approvals(
            connection,
            session_id=state._session_id,
            now=state._database_now,
            record=state._approval_supersession_recorder,
        )
        return record


@final
class _RepositoryInterpretationMutations:
    """Interpretation-event capability bound to one private operation transaction."""

    __slots__ = ("__state", "__verified_states")

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state
        # Transaction-local map ``state_id -> (decoded record, locked)``. A
        # ``composition_states`` row is append-only, so a row this transaction
        # has already read cannot change before it ends, and a row it read
        # FOR UPDATE stays locked until then. Publishing R cards for one
        # candidate therefore reads and decodes each anchor, head and
        # surfacing row once, not once per card. The head's *identity* is
        # still re-probed per card (it moves whenever a card appends a state).
        self.__verified_states: dict[str, tuple[CompositionStateRecord, bool]] = {}

    def _require_compose(self) -> None:
        state = self.__state
        state._require_active()
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind is not SessionOperationKind.COMPOSE
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)

    def _require_pending_creation_authority(self) -> None:
        state = self.__state
        state._require_active()
        context = state._operation_context
        if (
            type(context) is not SessionOperationContext
            or context.operation_kind not in {SessionOperationKind.COMPOSE, SessionOperationKind.PROPOSAL}
            or context.fence.session_id != state._session_id
        ):
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)

    @staticmethod
    def _state_column(value: Any) -> Any:
        return unwrap_state_column(value)

    @classmethod
    def _state_record(cls, row: Row[Any]) -> CompositionStateRecord:
        return CompositionStateRecord(
            id=UUID(row.id),
            session_id=UUID(row.session_id),
            version=row.version,
            source=row.source,
            sources=cls._state_column(row.sources),
            nodes=cls._state_column(row.nodes),
            edges=cls._state_column(row.edges),
            outputs=cls._state_column(row.outputs),
            metadata_=cls._state_column(row.metadata_),
            is_valid=row.is_valid,
            validation_errors=decode_stored_composition_validation_errors(row.validation_errors),
            created_at=_ensure_utc(row.created_at),
            derived_from_state_id=(UUID(row.derived_from_state_id) if row.derived_from_state_id is not None else None),
            composer_meta=read_composer_metadata(row.composer_meta),
        ).admitted()

    def _verified_state(self, state_id: str, *, lock: bool) -> CompositionStateRecord | None:
        """Read one same-session state row once per transaction, decoded once.

        A cached row is reused for a locking read only when this transaction
        already took its row lock; otherwise it is re-selected FOR UPDATE.
        """
        state = self.__state
        if state_id in self.__verified_states:
            record, locked = self.__verified_states[state_id]
            if locked or not lock:
                return record
        query = select(composition_states_table).where(
            composition_states_table.c.id == state_id,
            composition_states_table.c.session_id == state._session_id,
        )
        if lock:
            query = query.with_for_update()
        row = _resolve_mutation_connection(state._connection_token).execute(query).one_or_none()
        if row is None:
            return None
        record = self._state_record(row)
        self.__verified_states[state_id] = (record, lock)
        return record

    @staticmethod
    def _event_record(row: Row[Any]) -> InterpretationEventRecord:
        return InterpretationEventRecord(
            id=UUID(row.id),
            session_id=UUID(row.session_id),
            composition_state_id=(UUID(row.composition_state_id) if row.composition_state_id is not None else None),
            affected_node_id=row.affected_node_id,
            tool_call_id=row.tool_call_id,
            user_term=row.user_term,
            kind=InterpretationKind(row.kind) if row.kind is not None else None,
            llm_draft=row.llm_draft,
            accepted_value=row.accepted_value,
            choice=InterpretationChoice(row.choice),
            created_at=_ensure_utc(row.created_at),
            resolved_at=_ensure_utc(row.resolved_at) if row.resolved_at is not None else None,
            actor=row.actor,
            model_identifier=row.model_identifier,
            model_version=row.model_version,
            provider=row.provider,
            composer_skill_hash=row.composer_skill_hash,
            arguments_hash=row.arguments_hash,
            hash_domain_version=row.hash_domain_version,
            interpretation_source=InterpretationSource(row.interpretation_source),
            surface_origin=InterpretationSurfaceOrigin(row.surface_origin) if row.surface_origin is not None else None,
            runtime_model_identifier_at_resolve=row.runtime_model_identifier_at_resolve,
            runtime_model_version_at_resolve=row.runtime_model_version_at_resolve,
            approved_prompt_artifact_hash=row.approved_prompt_artifact_hash,
        )

    def create_or_reconcile_pending(
        self,
        command: SessionPendingInterpretationCommand,
        validator: SessionPendingInterpretationValidator,
    ) -> PendingInterpretationCreationResult:
        return self._create_pending(command, validator, policy=PendingInterpretationPolicy.RECONCILE)

    def create_pipeline_candidate_pending(
        self,
        command: SessionPendingInterpretationCommand,
        validator: SessionPendingInterpretationValidator,
    ) -> PendingInterpretationCreationResult:
        return self._create_pending(command, validator, policy=PendingInterpretationPolicy.PIPELINE_CANDIDATE)

    def _live_prompt_review_snapshot(
        self,
        live_state: CompositionStateRecord,
        *,
        affected_node_id: str,
        inline_blob_snapshot: SessionInlineBlobSnapshot | None,
    ) -> tuple[bool, PromptReviewSnapshot | None]:
        """Derive the review snapshot the live node shows, file-bound or inline.

        Returns ``(node_present, snapshot)``. The one derivation both the stale
        check and the insert use, so the anchor compared with a stored card is
        the anchor a fresh card stores, and both meet the same typed refusals:
        a file with no verified inline bytes is stale, and a file over an
        inline cap is refused by size, naming the cap (it can never run).
        """
        from elspeth.contracts.blobs import InlineBlobNotAdmittedError
        from elspeth.web.sessions.prompt_file_review import (
            PromptFileReviewStale,
            prompt_file_binding_paths,
            resolve_prompt_review_snapshot,
        )
        from elspeth.web.sessions.protocol import PromptFileTooLargeError

        node = next((item for item in live_state.nodes or () if item["id"] == affected_node_id), None)
        if node is None:
            return False, None
        options = node["options"]
        if prompt_file_binding_paths(options) and inline_blob_snapshot is None:
            raise PromptFileReviewStale()
        try:
            return True, resolve_prompt_review_snapshot(
                session_id=UUID(self.__state._session_id),
                node_id=affected_node_id,
                options=options,
                read_blob=inline_blob_snapshot.content if inline_blob_snapshot is not None else None,
                inline_when_unbound=True,
            )
        except InlineBlobNotAdmittedError as exc:
            if exc.limit_bytes is None:
                raise PromptFileReviewStale(node_id=affected_node_id) from exc
            raise PromptFileTooLargeError(
                node_id=affected_node_id,
                limit_bytes=exc.limit_bytes,
                aggregate=exc.reason == "aggregate_oversized",
            ) from exc

    def _mark_stale_prompt_review_snapshots(
        self,
        pending_sites: list[SessionPendingInterpretationSiteSnapshot],
        *,
        live_state: CompositionStateRecord,
        affected_node_id: str,
        inline_blob_snapshot: SessionInlineBlobSnapshot | None,
    ) -> list[SessionPendingInterpretationSiteSnapshot]:
        """Flag pending prompt cards whose stored snapshot no longer matches the live surface.

        The requirement anchor attests the prompt SKELETON, so resolving a
        vague-term slot keeps it while re-rendering the inline
        ``prompt_template``. Every card's stored snapshot binds the surface it
        showed (file-bound or inline), so after that resolve the card could
        never be approved for what runs (and a file card's editor save is
        refused beside the inline text). Flagging the card here makes the
        planner supersede it and issue a fresh card and snapshot in this same
        transaction. The live snapshot uses the derivation the insert path
        uses; a custody failure raises as it would there.
        """
        connection = _resolve_mutation_connection(self.__state._connection_token)
        session_id = self.__state._session_id
        stored = {
            row.event_id: row.anchor
            for row in connection.execute(
                select(prompt_review_snapshots_table.c.event_id, prompt_review_snapshots_table.c.anchor).where(
                    prompt_review_snapshots_table.c.session_id == session_id,
                    prompt_review_snapshots_table.c.event_id.in_(str(site.event.id) for site in pending_sites),
                )
            )
        }
        if not stored:
            return pending_sites
        _node_present, live_snapshot = self._live_prompt_review_snapshot(
            live_state, affected_node_id=affected_node_id, inline_blob_snapshot=inline_blob_snapshot
        )
        live_anchor = live_snapshot.anchor if live_snapshot is not None else None
        return [
            replace(site, file_snapshot_stale=True) if str(site.event.id) in stored and stored[str(site.event.id)] != live_anchor else site
            for site in pending_sites
        ]

    def _create_pending(
        self,
        command: SessionPendingInterpretationCommand,
        validator: SessionPendingInterpretationValidator,
        *,
        policy: PendingInterpretationPolicy,
    ) -> PendingInterpretationCreationResult:
        """Apply the canonical pending-review decision inside the exact live fence."""
        self._require_pending_creation_authority()
        if type(command) is not SessionPendingInterpretationCommand:
            raise TypeError("pending interpretation command must be exact")
        from elspeth.web.sessions.dead_site_supersession import review_anchor_fence
        from elspeth.web.sessions.pending_interpretation import (
            InterpretationNotLiteralError,
            _SessionPendingInterpretationPlanner,
            _SessionPendingInterpretationValidator,
        )

        if type(validator) is not _SessionPendingInterpretationValidator:
            raise TypeError("pending interpretation validator must be the exact validation-only capability")
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        state_id = str(command.composition_state_id)
        anchor_state = self._verified_state(state_id, lock=True)
        if anchor_state is None:
            raise ValueError(
                f"create_pending_interpretation_event: composition state {state_id!r} not found in session {state._session_id!r}"
            )
        live_state_id = connection.execute(
            select(composition_states_table.c.id)
            .where(composition_states_table.c.session_id == state._session_id)
            .where(composition_states_table.c.id == selected_state_id(state._session_id, state._operation_context))
            .limit(1)
            .with_for_update()
        ).scalar_one()
        live_state = self._verified_state(live_state_id, lock=True)
        if live_state is None:
            raise AuditIntegrityError("create_pending_interpretation_event: locked session head row disappeared")
        pending_rows = connection.execute(
            select(interpretation_events_table, review_anchor_fence().label("anchor_fence"))
            .where(
                interpretation_events_table.c.session_id == state._session_id,
                interpretation_events_table.c.affected_node_id == command.affected_node_id,
                interpretation_events_table.c.kind == command.kind.value,
                interpretation_events_table.c.choice == InterpretationChoice.PENDING.value,
                interpretation_events_table.c.interpretation_source == InterpretationSource.USER_APPROVED.value,
            )
            .order_by(interpretation_events_table.c.created_at, interpretation_events_table.c.id)
            .with_for_update()
        ).all()
        pending_sites: list[SessionPendingInterpretationSiteSnapshot] = []
        command_term = command.user_term.strip()
        for pending_row in pending_rows:
            # Every pending row at this (node, kind) is still read and locked,
            # but only a same-term row's surfacing graph is ever compared: the
            # planner skips other terms (and refuses a malformed term) before
            # it reads ``surfacing_state``. Filtering here removes the
            # R(R-1)/2 surfacing-state loads of R terms at one node and kind.
            same_term = type(pending_row.user_term) is str and pending_row.user_term.strip() == command_term
            pending_sites.append(
                SessionPendingInterpretationSiteSnapshot(
                    event=self._event_record(pending_row),
                    surfacing_state=(
                        self._verified_state(pending_row.composition_state_id, lock=False)
                        if same_term and pending_row.composition_state_id is not None
                        else None
                    ),
                )
            )
        # Every edit of a step can leave one replaced review here, each with its
        # whole draft: only the newest one of this term is ever read in full.
        superseded_terms = connection.execute(
            select(interpretation_events_table.c.id, interpretation_events_table.c.user_term)
            .where(
                interpretation_events_table.c.session_id == state._session_id,
                interpretation_events_table.c.affected_node_id == command.affected_node_id,
                interpretation_events_table.c.kind == command.kind.value,
                interpretation_events_table.c.choice == InterpretationChoice.SUPERSEDED.value,
                interpretation_events_table.c.interpretation_source == InterpretationSource.USER_APPROVED.value,
            )
            .order_by(interpretation_events_table.c.created_at.desc(), interpretation_events_table.c.id.desc())
        ).all()
        # A user-approved review always has its term: the schema refuses NULL for it.
        if any(type(row.user_term) is not str for row in superseded_terms):
            raise AuditIntegrityError("create_pending_interpretation_event: superseded review has malformed user_term")
        superseded_id = next((row.id for row in superseded_terms if row.user_term.strip() == command_term), None)
        superseded_rows = (
            connection.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == superseded_id)).all()
            if superseded_id is not None
            else []
        )
        review_disabled = bool(
            connection.execute(
                select(sessions_table.c.interpretation_review_disabled).where(sessions_table.c.id == state._session_id)
            ).scalar_one()
        )
        marker_exists = (
            connection.execute(
                select(interpretation_events_table.c.id)
                .where(
                    interpretation_events_table.c.session_id == state._session_id,
                    interpretation_events_table.c.interpretation_source == InterpretationSource.AUTO_INTERPRETED_OPT_OUT.value,
                    interpretation_events_table.c.kind.is_(None),
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )
        inline_blob_snapshot = validator.inline_blob_snapshot
        if inline_blob_snapshot is not None:
            inline_blob_snapshot.assert_current_rows(connection, session_id=UUID(state._session_id))
        if command.kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            pending_sites = self._mark_stale_prompt_review_snapshots(
                pending_sites, live_state=live_state, affected_node_id=command.affected_node_id, inline_blob_snapshot=inline_blob_snapshot
            )
        snapshot = SessionPendingInterpretationSnapshot(
            anchor_state=anchor_state,
            live_state=live_state,
            pending_sites=tuple(pending_sites),
            review_disabled=review_disabled,
            opt_out_marker_exists=marker_exists,
            reviewed_live_state=validator.read_reviewed_state(connection, live_state) if review_disabled else None,
            superseded_events=tuple(self._event_record(row) for row in superseded_rows),
        )
        if policy is PendingInterpretationPolicy.PIPELINE_CANDIDATE:
            candidate_terms = (
                connection.execute(
                    select(interpretation_events_table.c.user_term).where(
                        interpretation_events_table.c.session_id == state._session_id,
                        interpretation_events_table.c.composition_state_id == state_id,
                        interpretation_events_table.c.affected_node_id == command.affected_node_id,
                        interpretation_events_table.c.kind == command.kind.value,
                    )
                )
                .scalars()
                .all()
            )
            if any(term.strip() == command.user_term.strip() for term in candidate_terms):
                raise AuditIntegrityError("pipeline candidate review site already has immutable evidence")
        try:
            decision = _SessionPendingInterpretationPlanner.plan(command, snapshot, validator, policy=policy)
        except InterpretationNotLiteralError:
            if not snapshot.review_disabled or command.kind is not InterpretationKind.VAGUE_TERM:
                raise
            # Reconcile a human card for this term only, under the same lock and before any writes.
            snapshot = replace(snapshot, review_disabled=False, reviewed_live_state=None)
            decision = _SessionPendingInterpretationPlanner.plan(command, snapshot, validator, policy=policy)
        if type(decision) is not SessionPendingInterpretationDecision:
            raise TypeError("pending interpretation planner must return an exact decision")
        matching_term_ids = {
            site.event.id
            for site in snapshot.pending_sites
            if type(site.event.user_term) is str and site.event.user_term.strip() == command.user_term.strip()
        }
        # A decision may also RESULT in an already-terminal row for this site
        # (the sweep retired it first); supersession itself still only ever
        # applies to PENDING rows, so the subset check below keeps that scope.
        matching_terminal_ids = {
            event.id
            for event in snapshot.superseded_events
            if type(event.user_term) is str and event.user_term.strip() == command.user_term.strip()
        }
        if not set(decision.superseded_event_ids).issubset(matching_term_ids):
            raise SessionDerivedCustodyError
        if (
            decision.superseded_event_ids
            and state._operation_context is not None
            and in_composer_turn(connection, state._operation_context)
        ):
            # Replace cards on this turn's own revisions immediately. Keep
            # published cards until the reply transaction publishes the edit.
            fence = state._operation_context.fence.operation_id
            staged = {UUID(row.id) for row in pending_rows if row.anchor_fence == fence}
            decision = replace(decision, superseded_event_ids=tuple(eid for eid in decision.superseded_event_ids if eid in staged))
        # Every prompt card stores the surface it shows (an inline one with no
        # bindings), so the resolve can require the approval to name this
        # snapshot's anchor. Derive it before this method's first write (the
        # supersede below): a prompt event the live state cannot snapshot is
        # refused with nothing written.
        review_snapshot: PromptReviewSnapshot | None = None
        if decision.insert_event and command.kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            node_present, review_snapshot = self._live_prompt_review_snapshot(
                live_state, affected_node_id=command.affected_node_id, inline_blob_snapshot=inline_blob_snapshot
            )
            if not node_present:
                raise AuditIntegrityError("prompt review event has no live node to snapshot")
            if review_snapshot is None:
                raise AuditIntegrityError("prompt review event lost its surface during snapshot derivation")
        if decision.superseded_event_ids:
            superseded = connection.execute(
                update(interpretation_events_table)
                .where(
                    interpretation_events_table.c.id.in_(str(event_id) for event_id in decision.superseded_event_ids),
                    interpretation_events_table.c.session_id == state._session_id,
                    interpretation_events_table.c.choice == InterpretationChoice.PENDING.value,
                )
                # SUPERSEDED, not ABANDONED: a fresh surfacing of the same site
                # (changed identity, v1->v2 copy, or opt-out auto-interpretation)
                # obsoletes the old card while the session continues
                # (elspeth-dbc39dd367 adjudication, carried onto this extracted
                # planner by the multi-replica merge — the pre-extraction code
                # this repository replaced still wrote ABANDONED).
                .values(choice=InterpretationChoice.SUPERSEDED.value, resolved_at=command.created_at)
            )
            if superseded.rowcount != len(decision.superseded_event_ids):
                raise SessionDerivedCustodyError

        if not decision.insert_event:
            if decision.result_event_id not in (matching_term_ids | matching_terminal_ids):
                raise SessionDerivedCustodyError
            row = connection.execute(
                select(interpretation_events_table).where(
                    interpretation_events_table.c.id == str(decision.result_event_id),
                    interpretation_events_table.c.session_id == state._session_id,
                )
            ).one()
            return PendingInterpretationCreationResult(event=self._event_record(row), produced_state=None)

        if decision.result_event_id != command.event_id:
            raise SessionDerivedCustodyError
        if decision.choice is None or decision.interpretation_source is None:
            raise SessionDerivedCustodyError
        appended_state = decision.appended_state
        from elspeth.web.sessions.prompt_file_review import node_binds_prompt_file, review_follows_opt_out

        # Re-derived here, not trusted from the planner: a review that keeps
        # its card in every session must stay pending for a person.
        node_reads_file = node_binds_prompt_file(snapshot.live_state, command.affected_node_id)
        opt_out_applies = snapshot.review_disabled and review_follows_opt_out(
            snapshot.live_state, node_id=command.affected_node_id, kind=command.kind, user_term=command.user_term
        )
        if decision.choice is InterpretationChoice.PENDING:
            if opt_out_applies or decision.interpretation_source is not InterpretationSource.USER_APPROVED:
                raise SessionDerivedCustodyError
            if (
                decision.accepted_value is not None
                or decision.resolved_at is not None
                or decision.arguments_hash is not None
                or decision.hash_domain_version is not None
                or decision.approved_prompt_artifact_hash is not None
                or decision.ensure_opt_out_marker
                or appended_state is not None
            ):
                raise SessionDerivedCustodyError
        elif decision.choice is InterpretationChoice.OPTED_OUT:
            if (
                not opt_out_applies
                or decision.interpretation_source is not InterpretationSource.AUTO_INTERPRETED_OPT_OUT
                or decision.accepted_value != command.llm_draft
                or decision.resolved_at != command.created_at
                or not is_lower_sha256_hex(decision.arguments_hash)
                or decision.hash_domain_version != "v2"
                or not decision.ensure_opt_out_marker
                or appended_state is None
                or snapshot.reviewed_live_state is None
            ):
                raise SessionDerivedCustodyError
            if command.kind is InterpretationKind.VAGUE_TERM and node_reads_file:
                # No inline artifact hash covers a file-read prompt; the file
                # card's approval is what admits those bytes to a run.
                if decision.approved_prompt_artifact_hash is not None:
                    raise SessionDerivedCustodyError
            elif command.kind in {InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.VAGUE_TERM}:
                if not is_lower_sha256_hex(decision.approved_prompt_artifact_hash):
                    raise SessionDerivedCustodyError
            elif decision.approved_prompt_artifact_hash is not None:
                raise SessionDerivedCustodyError
            expected_meta = snapshot.reviewed_live_state.composer_meta
            if command.kind is InterpretationKind.SOURCE_DATA_CONTRACT:
                from elspeth.web.composer.implicit_decisions import merge_implicit_decisions_meta
                from elspeth.web.sessions.converters import state_from_record

                # Only the projection of the newly stamped fields may change.
                expected_meta = deep_freeze(
                    merge_implicit_decisions_meta(
                        expected_meta,
                        state_from_record(replace(snapshot.live_state, source=None, sources=appended_state.data.sources)),
                    )
                )
            if (
                appended_state.derived_from_state_id != snapshot.live_state.id
                or appended_state.provenance != "interpretation_resolve"
                or appended_state.created_at != command.created_at
                or appended_state.data.edges != snapshot.live_state.edges
                or appended_state.data.outputs != snapshot.live_state.outputs
                or appended_state.data.metadata_ != snapshot.live_state.metadata_
                or appended_state.data.composer_meta != expected_meta
            ):
                raise SessionDerivedCustodyError
        else:
            raise SessionDerivedCustodyError
        if decision.ensure_opt_out_marker and not snapshot.opt_out_marker_exists:
            connection.execute(
                insert(interpretation_events_table).values(
                    id=str(command.opt_out_marker_event_id),
                    session_id=state._session_id,
                    composition_state_id=None,
                    affected_node_id=None,
                    tool_call_id=None,
                    user_term=None,
                    kind=None,
                    llm_draft=None,
                    accepted_value=None,
                    choice=InterpretationChoice.OPTED_OUT.value,
                    created_at=command.created_at,
                    resolved_at=command.created_at,
                    actor="composer-llm",
                    model_identifier=None,
                    model_version=None,
                    provider=None,
                    composer_skill_hash=None,
                    arguments_hash=None,
                    hash_domain_version=None,
                    interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT.value,
                    runtime_model_identifier_at_resolve=None,
                    runtime_model_version_at_resolve=None,
                    approved_prompt_artifact_hash=None,
                    surface_origin=None,
                )
            )
        connection.execute(
            insert(interpretation_events_table).values(
                id=str(command.event_id),
                session_id=state._session_id,
                composition_state_id=state_id,
                affected_node_id=command.affected_node_id,
                tool_call_id=command.tool_call_id,
                user_term=command.user_term,
                kind=command.kind.value,
                llm_draft=command.llm_draft,
                accepted_value=decision.accepted_value,
                choice=decision.choice.value,
                created_at=command.created_at,
                resolved_at=decision.resolved_at,
                actor="composer-llm",
                model_identifier=command.model_identifier,
                model_version=command.model_version,
                provider=command.provider,
                composer_skill_hash=command.composer_skill_hash,
                arguments_hash=decision.arguments_hash,
                hash_domain_version=decision.hash_domain_version,
                interpretation_source=decision.interpretation_source.value,
                runtime_model_identifier_at_resolve=None,
                runtime_model_version_at_resolve=None,
                approved_prompt_artifact_hash=decision.approved_prompt_artifact_hash,
                surface_origin=command.surface_origin.value,
            )
        )
        if review_snapshot is not None:
            connection.execute(
                insert(prompt_review_snapshots_table).values(
                    event_id=str(command.event_id),
                    session_id=state._session_id,
                    anchor=review_snapshot.anchor,
                    snapshot_json=review_snapshot.payload(),
                    created_at=command.created_at,
                )
            )
        appended_record = None
        if appended_state is not None:
            predecessor = connection.execute(
                select(composition_states_table.c.id).where(
                    composition_states_table.c.id == str(appended_state.derived_from_state_id),
                    composition_states_table.c.session_id == state._session_id,
                )
            ).one_or_none()
            if predecessor is None:
                raise SessionDerivedCustodyError
            version = int(
                connection.execute(
                    select(func.coalesce(func.max(composition_states_table.c.version), 0) + 1).where(
                        composition_states_table.c.session_id == state._session_id
                    )
                ).scalar_one()
            )
            data = appended_state.data
            # An automatic decision can be private to a composing turn.
            connection.execute(
                insert(composition_states_table).values(
                    id=str(appended_state.id),
                    session_id=state._session_id,
                    version=version,
                    source=None,
                    sources=_composition_state_column(data.sources),
                    nodes=_composition_state_column(data.nodes),
                    edges=_composition_state_column(data.edges),
                    outputs=_composition_state_column(data.outputs),
                    metadata_=_composition_state_column(data.metadata_),
                    is_valid=data.is_valid,
                    validation_errors=serialize_composition_validation_errors(data.validation_errors),
                    composer_meta=_composition_state_column(data.composer_meta),
                    creator_operation_id=state._operation_context.fence.operation_id if state._operation_context is not None else None,
                    derived_from_state_id=str(appended_state.derived_from_state_id),
                    provenance=appended_state.provenance,
                    created_at=appended_state.created_at,
                )
            )
            from elspeth.web.sessions.dead_site_supersession import supersede_dead_site_pending_interpretation_events

            appended_record = CompositionStateRecord(
                id=appended_state.id,
                session_id=UUID(state._session_id),
                version=version,
                source=None,
                sources=data.sources,
                nodes=data.nodes,
                edges=data.edges,
                outputs=data.outputs,
                metadata_=data.metadata_,
                is_valid=data.is_valid,
                validation_errors=data.validation_errors,
                created_at=appended_state.created_at,
                derived_from_state_id=appended_state.derived_from_state_id,
                composer_meta=data.composer_meta,
            )
            if not in_composer_turn(connection, state._operation_context):
                publish_state(connection, state._session_id, str(appended_state.id))
                supersede_dead_site_pending_interpretation_events(
                    connection,
                    session_id=state._session_id,
                    build_state_record=lambda: appended_record,
                    now=state._database_now,
                )
                supersede_open_approvals(
                    connection,
                    session_id=state._session_id,
                    now=state._database_now,
                    record=state._approval_supersession_recorder,
                )
        row = connection.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == str(command.event_id))).one()
        return PendingInterpretationCreationResult(
            event=self._event_record(row),
            produced_state=appended_record,
            decided_on=live_state if appended_record is not None else None,
        )

    def record_session_opt_out(
        self,
        *,
        event_id: UUID,
        actor: str,
        opted_out_at: datetime,
    ) -> tuple[InterpretationEventRecord, bool]:
        self._require_compose()
        state = self.__state
        state._validate_uuid(event_id, field_name="event_id")
        if type(opted_out_at) is not datetime:
            raise TypeError("opted_out_at must be an exact datetime")
        opted_out_at = _ensure_utc(opted_out_at)
        connection = _resolve_mutation_connection(state._connection_token)
        existing = connection.execute(
            select(interpretation_events_table)
            .where(interpretation_events_table.c.session_id == state._session_id)
            .where(interpretation_events_table.c.interpretation_source == InterpretationSource.AUTO_INTERPRETED_OPT_OUT.value)
            .order_by(interpretation_events_table.c.created_at, interpretation_events_table.c.id)
            .limit(1)
        ).one_or_none()
        if existing is not None:
            return self._event_record(existing), False

        connection.execute(
            insert(interpretation_events_table).values(
                id=str(event_id),
                session_id=state._session_id,
                composition_state_id=None,
                affected_node_id=None,
                tool_call_id=None,
                user_term=None,
                kind=None,
                llm_draft=None,
                accepted_value=None,
                choice=InterpretationChoice.OPTED_OUT.value,
                created_at=opted_out_at,
                resolved_at=opted_out_at,
                actor=actor,
                model_identifier=None,
                model_version=None,
                provider=None,
                composer_skill_hash=None,
                arguments_hash=None,
                hash_domain_version=None,
                interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT.value,
                runtime_model_identifier_at_resolve=None,
                runtime_model_version_at_resolve=None,
                approved_prompt_artifact_hash=None,
                surface_origin=None,
            )
        )
        result = connection.execute(
            update(sessions_table)
            .where(sessions_table.c.id == state._session_id)
            .values(interpretation_review_disabled=True, updated_at=opted_out_at)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError
        row = connection.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == str(event_id))).one()
        return self._event_record(row), True

    def record_auto_interpreted_no_surfaces_event(
        self,
        *,
        event_id: UUID,
        actor: str,
        kind: InterpretationKind,
        tool_call_id: str,
        model_identifier: str,
        model_version: str,
        provider: str,
        composer_skill_hash: str,
        created_at: datetime,
    ) -> InterpretationEventRecord:
        self._require_compose()
        state = self.__state
        state._validate_uuid(event_id, field_name="event_id")
        if type(kind) is not InterpretationKind:
            raise TypeError("kind must be an exact InterpretationKind")
        if type(tool_call_id) is not str or not tool_call_id.strip():
            raise AuditIntegrityError("Rate-cap event requires its tool call identity")
        if type(created_at) is not datetime:
            raise TypeError("created_at must be an exact datetime")
        created_at = _ensure_utc(created_at)
        connection = _resolve_mutation_connection(state._connection_token)
        connection.execute(
            insert(interpretation_events_table).values(
                id=str(event_id),
                session_id=state._session_id,
                composition_state_id=None,
                affected_node_id=None,
                tool_call_id=tool_call_id,
                user_term=None,
                kind=kind.value,
                llm_draft=None,
                accepted_value=None,
                choice=InterpretationChoice.OPTED_OUT.value,
                created_at=created_at,
                resolved_at=created_at,
                actor=actor,
                model_identifier=model_identifier,
                model_version=model_version,
                provider=provider,
                composer_skill_hash=composer_skill_hash,
                arguments_hash=None,
                hash_domain_version=None,
                interpretation_source=InterpretationSource.AUTO_INTERPRETED_NO_SURFACES.value,
                runtime_model_identifier_at_resolve=None,
                runtime_model_version_at_resolve=None,
                approved_prompt_artifact_hash=None,
                surface_origin=None,
            )
        )
        row = connection.execute(select(interpretation_events_table).where(interpretation_events_table.c.id == str(event_id))).one()
        return self._event_record(row)

    def resolve_pending_event(
        self,
        *,
        event_id: UUID,
        choice: InterpretationChoice,
        accepted_value: str | None,
        resolved_at: datetime,
        actor: str,
        arguments_hash: str,
        hash_domain_version: str,
        runtime_model_identifier: str | None,
        runtime_model_version: str | None,
        approved_prompt_artifact_hash: str | None,
    ) -> None:
        """Settle one pending interpretation event under exact COMPOSE custody (P4-D6 family A2b).

        The service selected the pending row under the session write lock in
        this same transaction and computed the audit values; the immutability
        trigger's IntegrityError is classified by the caller.
        """
        self._require_compose()
        state = self.__state
        state._validate_uuid(event_id, field_name="event_id")
        if type(choice) is not InterpretationChoice:
            raise TypeError("choice must be an exact InterpretationChoice")
        if type(resolved_at) is not datetime:
            raise TypeError("resolved_at must be an exact datetime")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(interpretation_events_table)
            .where(interpretation_events_table.c.id == str(event_id))
            .where(interpretation_events_table.c.session_id == state._session_id)
            .where(interpretation_events_table.c.choice == InterpretationChoice.PENDING.value)
            .values(
                choice=choice.value,
                accepted_value=accepted_value,
                resolved_at=resolved_at,
                actor=actor,
                arguments_hash=arguments_hash,
                hash_domain_version=hash_domain_version,
                runtime_model_identifier_at_resolve=runtime_model_identifier,
                runtime_model_version_at_resolve=runtime_model_version,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            )
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError


@final
class _RepositoryRunMutations:
    """Run-event capability bound to one private fenced transaction."""

    __slots__ = ("__state",)

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state

    def _require_execute(self) -> SessionOperationContext:
        context = self.__state._operation_context
        if context is None or context.operation_kind is not SessionOperationKind.EXECUTE:
            raise AuditIntegrityError("run mutation is not authorized for this operation kind")
        return context

    def check_approval_binding(self, *, state_id: UUID, approval: ApprovalGateInputs) -> AdmissionRefusalReason | None:
        """Preflight the exact state under the same EXECUTE fence as run creation.

        The durable permit repeats this check after pending-run creation and
        on recovery, so a decision changed between transactions cannot admit
        the worker.
        """
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(state_id, field_name="state_id")
        if not isinstance(approval, ApprovalGateInputs):
            raise TypeError("approval must be ApprovalGateInputs")
        conn = _resolve_mutation_connection(state._connection_token)
        owned_state = conn.execute(
            select(composition_states_table.c.id)
            .where(composition_states_table.c.id == str(state_id), composition_states_table.c.session_id == state._session_id)
            .with_for_update()
        ).one_or_none()
        if owned_state is None:
            raise SessionDerivedCustodyError
        approved = RepositoryApprovalAuthority.approved_bindings(
            state._connection_token, session_id=state._session_id, state_id=str(state_id)
        )
        return evaluate_approval_gate(approved=approved, compiled=approval.binding)

    def create_pending_run(
        self,
        *,
        run_id: UUID,
        state_id: UUID,
        pipeline_yaml: str | None,
        started_at: datetime,
        execution_input: RunExecutionInput | None = None,
    ) -> RunRecord:
        """Create the one pending run owned by this exact EXECUTE lease."""
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        state._validate_uuid(state_id, field_name="state_id")
        if type(pipeline_yaml) not in {str, type(None)}:
            raise TypeError("pipeline_yaml must be an exact string or None")
        if type(started_at) is not datetime:
            raise TypeError("started_at must be an exact datetime")
        if started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
        started_at = started_at.astimezone(UTC)
        connection = _resolve_mutation_connection(state._connection_token)
        owned_state = connection.execute(
            select(composition_states_table.c.id)
            .where(
                composition_states_table.c.id == str(state_id),
                composition_states_table.c.session_id == state._session_id,
            )
            .with_for_update()
        ).one_or_none()
        if owned_state is None:
            raise SessionDerivedCustodyError
        active = connection.execute(
            select(runs_table.c.id)
            .where(
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(("pending", "running")),
            )
            .limit(1)
        ).one_or_none()
        if active is not None:
            raise RunAlreadyActiveError(state._session_id)
        try:
            connection.execute(
                insert(runs_table).values(
                    id=str(run_id),
                    session_id=state._session_id,
                    state_id=str(state_id),
                    status="pending",
                    started_at=started_at,
                    rows_processed=0,
                    rows_failed=0,
                    pipeline_yaml=pipeline_yaml,
                )
            )
        except IntegrityError as exc:
            raise RunAlreadyActiveError(state._session_id) from exc
        if execution_input is not None:
            envelope_values = asdict(execution_input)
            envelope_values["envelope"] = json.loads(envelope_values.pop("envelope_json"))
            connection.execute(
                insert(run_execution_inputs_table).values(run_id=str(run_id), created_at=state._database_now, **envelope_values)
            )
            RepositoryRunStartPermitAuthority.create_pending(state._connection_token, run_id=str(run_id))
            self.rebind_run_ownership(run_id=run_id)
            connection.execute(update(runs_table).where(runs_table.c.id == str(run_id)).values(saga_state="start_intent"))
        return RunRecord(
            id=run_id,
            session_id=UUID(state._session_id),
            state_id=state_id,
            status="pending",
            started_at=started_at,
            finished_at=None,
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error=None,
            landscape_run_id=None,
            pipeline_yaml=pipeline_yaml,
            saga_state=RunSagaState.START_INTENT if execution_input is not None else RunSagaState.DRAFT,
        )

    def assess_start_admission(
        self, *, run_id: UUID, policy: ChargeableAdmissionPolicy, approval: ApprovalGateInputs | None = None
    ) -> RunStartPermitRecord:
        state = self.__state
        state._require_active()
        context = self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        permit = RepositoryRunStartPermitAuthority.assess(
            state._connection_token, run_id=str(run_id), context=context, now=state._database_now, policy=policy, approval=approval
        )
        self._record_admission_refusal(run_id, permit)
        return permit

    def issue_start_permit(
        self, *, run_id: UUID, policy: ChargeableAdmissionPolicy, approval: ApprovalGateInputs | None = None
    ) -> RunStartPermitRecord:
        state = self.__state
        state._require_active()
        context = self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        permit = RepositoryRunStartPermitAuthority.issue(
            state._connection_token, run_id=str(run_id), context=context, now=state._database_now, policy=policy, approval=approval
        )
        self._record_admission_refusal(run_id, permit)
        return permit

    def _record_admission_refusal(self, run_id: UUID, permit: RunStartPermitRecord) -> None:
        refusal = permit.execution_refusal or permit.admission_decision
        if refusal is not None and not refusal.allowed:
            reason = refusal.refusal_reason
            assert reason is not None
            self.append_terminal_run_event_once(
                run_id=run_id,
                timestamp=self.__state._database_now,
                event_type="failed",
                data={"status": "failed", "detail": f"Run admission refused: {reason.value}", "node_id": None},
            )

    def observe_start_permit_for_cleanup(self, *, run_id: UUID) -> RunStartPermitRecord:
        state = self.__state
        state._require_active()
        context = self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        return RepositoryRunStartPermitAuthority.observe_for_cleanup(state._connection_token, run_id=str(run_id), context=context)

    def verify_start_permit_for_recovery(self, *, run_id: UUID) -> None:
        state = self.__state
        state._require_active()
        self._require_execute()
        run = state._require_run(run_id)
        RepositoryRunStartPermitAuthority.verify_for_recovery(
            state._connection_token, run_id=str(run_id), cancel_requested=run.cancel_requested_at is not None
        )

    def complete_admission_refusal(self, *, run_id: UUID) -> None:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        row = state._require_run(run_id)
        if row.status != "failed" or row.saga_state not in {"admission_refusal_pending", "terminal"}:
            raise AuditIntegrityError("Run is not awaiting admission refusal reconciliation")
        _resolve_mutation_connection(state._connection_token).execute(
            update(runs_table).where(runs_table.c.id == str(run_id)).values(saga_state="terminal")
        )

    def rebind_run_ownership(self, *, run_id: UUID) -> RunSagaState:
        state = self.__state
        state._require_active()
        context = self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        conn = _resolve_mutation_connection(state._connection_token)
        run = conn.execute(select(runs_table).where(runs_table.c.id == str(run_id)).with_for_update()).one()
        if run.session_id != state._session_id:
            raise SessionDerivedCustodyError
        fence = conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == state._session_id)
        ).one()
        if conn.dialect.name == "postgresql" and run.owner_instance_id is not None and run.owner_instance_id != fence.owner_instance_id:
            previous_member = conn.execute(
                select(web_instances_table.c.lease_expires_at)
                .where(
                    web_instances_table.c.instance_id == run.owner_instance_id,
                )
                .with_for_update()
            ).one_or_none()
            if previous_member is None or _ensure_utc(previous_member.lease_expires_at) > state._database_now:
                raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
        _RepositoryBlobMutations(state)._adopt_pending_run_outputs(run_id=run_id)
        conn.execute(
            update(runs_table)
            .where(runs_table.c.id == str(run_id))
            .values(
                owner_instance_id=fence.owner_instance_id,
                owner_epoch=context.fence.operation_epoch,
                owner_lease_expires_at=fence.lease_expires_at,
            )
        )
        return RunSagaState(run.saga_state)

    def mark_recovery_outputs_finalized(self, *, run_id: UUID, finalize_failure: str | None) -> None:
        """Close a terminal run's output step.

        ``finalize_failure`` closes it after recovery gave up on finalizing the
        outputs: the failure is recorded in the same UPDATE (kept out of the
        way of an error the run already carries) so the stop is never silent.
        """
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        if finalize_failure is not None and (type(finalize_failure) is not str or not finalize_failure.strip()):
            raise TypeError("finalize_failure must be a non-blank str")
        statement = (
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(tuple(SESSION_TERMINAL_RUN_STATUS_VALUES)),
            )
            .values(saga_state="terminal")
        )
        if finalize_failure is not None:
            statement = statement.values(error=func.coalesce(runs_table.c.error, finalize_failure))
        result = _resolve_mutation_connection(state._connection_token).execute(statement)
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def mark_recovery_required(self, *, run_id: UUID, reason: RecoveryRequiredReason) -> None:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        if type(reason) is not RecoveryRequiredReason:
            raise TypeError("reason must be an exact RecoveryRequiredReason")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(("pending", "running")),
            )
            .values(saga_state="recovery_required", recovery_required_reason=reason.value)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def mark_recovery_required_unless_cancelled(self, *, run_id: UUID, reason: RecoveryRequiredReason) -> bool:
        """Mark the run recovery-required unless the user's cancel is durable; return whether it wrote.

        Cancel requests take the same session lock as this transaction, so the
        predicate is current: a cancel committed after the caller decided wins,
        and the caller decides again. Any other row it cannot write raises, as
        ``mark_recovery_required`` does.
        """
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        if type(reason) is not RecoveryRequiredReason:
            raise TypeError("reason must be an exact RecoveryRequiredReason")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(("pending", "running")),
                runs_table.c.cancel_requested_at.is_(None),
            )
            .values(saga_state="recovery_required", recovery_required_reason=reason.value)
        )
        if result.rowcount == 1:
            return True
        run = state._require_run(run_id)
        if run.status in ("pending", "running") and run.cancel_requested_at is not None:
            return False
        raise SessionDerivedCustodyError

    def mark_recovery_settlement(self, *, run_id: UUID, reason: RecoveryRequiredReason, message: str, source: CancellationSource) -> None:
        """Attach the audited recovery cause to a cancelled run."""
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        if type(reason) is not RecoveryRequiredReason:
            raise TypeError("reason must be an exact RecoveryRequiredReason")
        if type(message) is not str or not message:
            raise TypeError("message must be a non-empty exact string")
        if type(source) is not CancellationSource or source not in (CancellationSource.OPERATOR, CancellationSource.RECONCILER):
            raise TypeError("source must be a recovery cancellation source")
        first = runs_table.c.cancellation_source.is_(None)
        statement = (
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status == "cancelled",
                runs_table.c.cancel_requested_at.is_(None),
                runs_table.c.error.is_(None) | (runs_table.c.error == message),
                first | ((runs_table.c.cancellation_source == source.value) & (runs_table.c.recovery_required_reason == reason.value)),
            )
            .values(cancellation_source=source.value, recovery_required_reason=reason.value, error=message)
        )
        if source is CancellationSource.OPERATOR:
            # Keep the unbegun run discoverable until output finalization commits.
            statement = statement.values(saga_state=case((first, RunSagaState.CANCEL_PENDING.value), else_=runs_table.c.saga_state))
        result = _resolve_mutation_connection(state._connection_token).execute(statement)
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def require_recovery_settlement_open(self, *, run_id: UUID) -> None:
        """Refuse a recovery settlement once the user's cancellation is durable.

        Cancel requests take the same session lock as this transaction, so the
        locked read is current: user intent always wins over recovery.
        """
        state = self.__state
        state._require_active()
        self._require_execute()
        if state._require_run(run_id).cancel_requested_at is not None:
            raise RecoverySettlementSupersededError(run_id)

    def mark_unclosable_success_recovery_required(self, *, run_id: UUID) -> None:
        """Fail closed a successful run whose terminal event recovery cannot write honestly.

        Its outcome stays as recorded; ``recovery_required`` takes it out of
        discovery so an operator can inspect the disagreement.
        """
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(("completed", "completed_with_failures", "empty")),
                runs_table.c.saga_state == "cancel_pending",
            )
            .values(saga_state="recovery_required", recovery_required_reason=RecoveryRequiredReason.UNKNOWN.value)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    def transition_run_status(
        self,
        *,
        run_id: UUID,
        status: SessionRunStatus,
        error: str | None,
        landscape_run_id: str | None,
        rows_processed: int | None,
        rows_succeeded: int | None,
        rows_failed: int | None,
        rows_routed_success: int | None,
        rows_routed_failure: int | None,
        rows_quarantined: int | None,
    ) -> None:
        """Advance one owned run without leaving the EXECUTE transaction."""
        state = self.__state
        state._require_active()
        self._require_execute()
        current = state._require_run(run_id)
        status_value: object = status
        if type(status_value) is not str or status_value not in SESSION_RUN_STATUS_VALUES:
            raise ValueError(f"status must be one of {sorted(SESSION_RUN_STATUS_VALUES)}")
        current_status = cast(SessionRunStatus, current.status)
        allowed = LEGAL_RUN_TRANSITIONS[current_status]
        if status not in allowed:
            raise IllegalRunTransitionError(current_status, status, allowed)
        if landscape_run_id is not None and current.landscape_run_id is not None:
            raise ValueError(f"landscape_run_id already set to {current.landscape_run_id!r}; cannot overwrite")
        if status in OPERATOR_COMPLETION_RUN_STATUS_VALUES and not (landscape_run_id or current.landscape_run_id):
            raise ValueError(f"{status} status requires landscape_run_id")
        if status == "failed" and not error:
            raise ValueError("failed status requires error")
        values: dict[str, Any] = {"status": status}
        if status == "running":
            values["saga_state"] = "running"
        if status in SESSION_TERMINAL_RUN_STATUS_VALUES:
            values["finished_at"] = state._database_now
        optional_values = {
            "error": error,
            "landscape_run_id": landscape_run_id,
            "rows_processed": rows_processed,
            "rows_succeeded": rows_succeeded,
            "rows_failed": rows_failed,
            "rows_routed_success": rows_routed_success,
            "rows_routed_failure": rows_routed_failure,
            "rows_quarantined": rows_quarantined,
        }
        values.update({key: value for key, value in optional_values.items() if value is not None})
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(runs_table)
            .where(
                runs_table.c.id == str(run_id),
                runs_table.c.session_id == state._session_id,
                runs_table.c.status == current_status,
            )
            .values(**values)
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError

    @staticmethod
    def _validate_event_type(value: object) -> SessionRunEventType:
        if type(value) is not str or value not in SESSION_RUN_EVENT_TYPE_VALUES:
            raise ValueError(f"event_type must be one of {sorted(SESSION_RUN_EVENT_TYPE_VALUES)}")
        return cast(SessionRunEventType, value)

    @staticmethod
    def _event_record(row: Row[Any]) -> RunEventRecord:
        return RunEventRecord(
            id=UUID(row.id),
            run_id=UUID(row.run_id),
            sequence=row.sequence,
            timestamp=_ensure_utc(row.timestamp),
            event_type=row.event_type,
            data=row.data,
        )

    def append_terminal_run_event_once(
        self,
        *,
        run_id: UUID,
        timestamp: datetime,
        event_type: SessionRunEventType,
        data: Mapping[str, Any],
    ) -> RunEventRecord:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._validate_uuid(run_id, field_name="run_id")
        state._require_run(run_id)
        if event_type not in {"completed", "failed", "cancelled"}:
            raise ValueError("terminal event type required")
        row = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(run_events_table).where(
                    run_events_table.c.run_id == str(run_id),
                    run_events_table.c.event_type.in_(("completed", "failed", "cancelled")),
                )
            )
            .one_or_none()
        )
        if row is not None:
            if row.event_type != event_type:
                raise AuditIntegrityError("Run terminal event contradicts the authoritative result")
            return self._event_record(row)
        return self.append_run_event(run_id=run_id, timestamp=timestamp, event_type=event_type, data=data)

    def append_run_event(
        self,
        *,
        run_id: UUID,
        timestamp: datetime,
        event_type: SessionRunEventType,
        data: Mapping[str, Any],
    ) -> RunEventRecord:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        if type(timestamp) is not datetime:
            raise TypeError("timestamp must be an exact datetime")
        if timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        timestamp = timestamp.astimezone(UTC)
        event_type = self._validate_event_type(event_type)
        payload = deep_thaw(data)
        run_id_text = str(run_id)
        sequence = (
            int(
                _resolve_mutation_connection(state._connection_token)
                .execute(select(func.coalesce(func.max(run_events_table.c.sequence), 0)).where(run_events_table.c.run_id == run_id_text))
                .scalar_one()
            )
            + 1
        )
        event_id = uuid4()
        record = RunEventRecord(
            id=event_id,
            run_id=run_id,
            sequence=sequence,
            timestamp=timestamp,
            event_type=event_type,
            data=payload,
        )
        _resolve_mutation_connection(state._connection_token).execute(
            insert(run_events_table).values(
                id=str(event_id),
                run_id=run_id_text,
                sequence=sequence,
                timestamp=timestamp,
                event_type=event_type,
                data=payload,
            )
        )
        return record

    def list_run_events_after(
        self,
        *,
        run_id: UUID,
        after_sequence: int,
    ) -> tuple[RunEventRecord, ...]:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative exact integer")
        event_count, minimum_sequence, maximum_sequence = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(
                    func.count(run_events_table.c.id),
                    func.min(run_events_table.c.sequence),
                    func.max(run_events_table.c.sequence),
                ).where(run_events_table.c.run_id == str(run_id))
            )
            .one()
        )
        if event_count and (minimum_sequence != 1 or maximum_sequence != event_count):
            raise AuditIntegrityError("Tier 1: run_events.sequence is nonpositive or noncontiguous")
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(run_events_table)
                .where(
                    run_events_table.c.run_id == str(run_id),
                    run_events_table.c.sequence > after_sequence,
                )
                .order_by(run_events_table.c.sequence)
            )
            .all()
        )
        return tuple(self._event_record(row) for row in rows)


@final
class _RepositoryBlobMutations:
    """Blob/run-custody capability bound to one private fenced transaction."""

    __slots__ = ("__state",)

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state

    def _require_operation_kinds(self, allowed: frozenset[SessionOperationKind]) -> SessionOperationContext:
        context = self.__state._operation_context
        if context is None or context.operation_kind not in allowed:
            raise AuditIntegrityError("blob mutation is not authorized for this operation kind")
        return context

    def _require_execute(self) -> SessionOperationContext:
        return self._require_operation_kinds(frozenset({SessionOperationKind.EXECUTE}))

    @staticmethod
    def _validate_link_direction(value: object) -> BlobRunLinkDirection:
        if type(value) is not str or value not in BLOB_RUN_LINK_DIRECTIONS:
            raise ValueError(f"direction must be one of {sorted(BLOB_RUN_LINK_DIRECTIONS)}")
        return cast(BlobRunLinkDirection, value)

    @staticmethod
    def _validate_resolutions(value: object) -> Sequence[ResolvedBlobContent]:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
            raise TypeError("resolutions must be a sequence")
        return cast(Sequence[ResolvedBlobContent], value)

    @staticmethod
    def _blob_record(row: Row[Any]) -> BlobRecord:
        if row.status not in BLOB_STATUSES:
            raise AuditIntegrityError(f"Tier 1: blobs.status is {row.status!r}, expected one of {sorted(BLOB_STATUSES)}")
        if row.created_by not in BLOB_CREATORS:
            raise AuditIntegrityError(f"Tier 1: blobs.created_by is {row.created_by!r}, expected one of {sorted(BLOB_CREATORS)}")
        if row.mime_type not in STORAGE_MIME_TYPES:
            raise AuditIntegrityError(f"Tier 1: blobs.mime_type is {row.mime_type!r}, not in the storage MIME set")
        if row.creation_modality not in {modality.value for modality in CreationModality}:
            raise AuditIntegrityError(
                "Tier 1: blobs.creation_modality is "
                f"{row.creation_modality!r}, expected one of {sorted(modality.value for modality in CreationModality)}"
            )
        return BlobRecord(
            id=UUID(row.id),
            session_id=UUID(row.session_id),
            filename=row.filename,
            mime_type=row.mime_type,
            size_bytes=row.size_bytes,
            content_hash=row.content_hash,
            storage_path=row.storage_path,
            created_at=_ensure_utc(row.created_at),
            created_by=row.created_by,
            source_description=row.source_description,
            status=row.status,
            creation_modality=CreationModality(row.creation_modality),
            created_from_message_id=row.created_from_message_id,
            creating_model_identifier=row.creating_model_identifier,
            creating_model_version=row.creating_model_version,
            creating_provider=row.creating_provider,
            creating_composer_skill_hash=row.creating_composer_skill_hash,
            creating_arguments_hash=row.creating_arguments_hash,
        )

    def read_blob(self, *, blob_id: UUID) -> BlobRecord:
        """Return metadata only when the row remains in fenced session custody."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_READ_OPERATION_KINDS)
        return self._blob_record(state._require_blob(blob_id))

    def inspect_blob_mutation(self, *, blob_id: UUID, tool_name: Literal["update_blob", "delete_blob"]) -> BlobMutationObservation:
        """Read both ledgers and phase-consistent metadata without recovery."""
        state = self.__state
        state._require_active()
        if tool_name == "update_blob":
            self._require_operation_kinds(_BLOB_REPLACEMENT_OPERATION_KINDS)
        elif tool_name == "delete_blob":
            self._require_operation_kinds(_BLOB_DELETION_OPERATION_KINDS)
        else:
            raise ValueError("blob admission requires update_blob or delete_blob")
        # Preserve global deletion-before-replacement lock order, including
        # the atomic producer's all-NULL schema before qualified parsing.
        atomic = self.read_atomic_blob_deletion(blob_id=blob_id)
        deletion = atomic if atomic is not None else self._read_blob_deletion_locked(blob_id=blob_id)
        replacement = self._read_blob_replacement_locked(blob_id=blob_id)
        if deletion is not None and replacement is not None:
            raise AuditIntegrityError("blob has mutually exclusive deletion and replacement ledgers")
        row = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blobs_table).where(blobs_table.c.id == str(blob_id), blobs_table.c.session_id == state._session_id).with_for_update()
            )
            .one_or_none()
        )
        blob = self._blob_record(row) if row is not None else None
        if replacement is not None:
            replacement.require_current_metadata(blob)
        return BlobMutationObservation(blob=blob, deletion=deletion, replacement=replacement)

    def _require_blob_mutation_exclusion(self, accepting_proposal_id: UUID | None, *, replacement: bool) -> None:
        context = self._require_operation_kinds(_BLOB_REPLACEMENT_OPERATION_KINDS if replacement else _BLOB_DELETION_OPERATION_KINDS)
        if context.operation_kind is SessionOperationKind.PROPOSAL:
            if type(accepting_proposal_id) is not UUID:
                raise AuditIntegrityError("proposal blob mutation requires an exact accepting proposal identity")
        elif accepting_proposal_id is not None:
            raise AuditIntegrityError("non-proposal blob mutation cannot exclude proposal retention")

    def _require_blob_replacement_prerequisites(
        self, *, expected: BlobRecord, replacement: BlobRecord, max_storage_per_session: int, accepting_proposal_id: UUID | None
    ) -> BlobRecord:
        state = self.__state
        actual = self._blob_record(state._require_blob(expected.id))
        if actual != expected:
            raise AuditIntegrityError("ready blob metadata changed before replacement intent")
        if actual.status != "ready" or actual.content_hash is None:
            raise AuditIntegrityError("blob replacement requires ready metadata with a content hash")
        immutable_projection = (
            ("id", replacement.id, expected.id),
            ("session_id", replacement.session_id, expected.session_id),
            ("filename", replacement.filename, expected.filename),
            ("mime_type", replacement.mime_type, expected.mime_type),
            ("storage_path", replacement.storage_path, expected.storage_path),
            ("created_at", replacement.created_at, expected.created_at),
            # created_by is not pinned: update_blob records an agent rewrite as the assistant's file.
            ("source_description", replacement.source_description, expected.source_description),
            ("status", replacement.status, expected.status),
        )
        for field_name, replacement_value, expected_value in immutable_projection:
            if replacement_value != expected_value:
                raise AuditIntegrityError(f"blob replacement changed immutable field {field_name}")
        if replacement.content_hash is None or type(replacement.size_bytes) is not int or replacement.size_bytes < 0:
            raise AuditIntegrityError("blob replacement requires exact proposed size and content hash")
        self._require_blob_replacement_retention_and_quota(
            actual, replacement=replacement, max_storage_per_session=max_storage_per_session, accepting_proposal_id=accepting_proposal_id
        )
        return actual

    def _require_blob_replacement_retention_and_quota(
        self, actual: BlobRecord, *, replacement: BlobRecord, max_storage_per_session: int, accepting_proposal_id: UUID | None
    ) -> None:
        state = self.__state
        self._require_blob_deletion_retention_clear(
            actual,
            accepting_proposal_id=accepting_proposal_id,
            accepting_tool_name="update_blob" if accepting_proposal_id is not None else None,
        )
        connection = _resolve_mutation_connection(state._connection_token)
        current_total = session_storage_bytes_on_connection(connection, session_id=state._session_id)
        if type(current_total) is not int:
            raise AuditIntegrityError("Tier 1: blob quota total must be an exact integer")
        if current_total - actual.size_bytes + replacement.size_bytes > max_storage_per_session:
            from elspeth.contracts.blobs import BlobQuotaExceededError

            raise BlobQuotaExceededError(state._session_id, current_bytes=current_total, limit_bytes=max_storage_per_session)
        RepositoryQuotaAuthority.admit_storage_bytes(
            state._connection_token,
            session_id=state._session_id,
            additional_bytes=replacement.size_bytes - actual.size_bytes,
            operation="blob_replacement",
            record=state._quota_exceeded_recorder,
        )

    def admit_blob_replacement(
        self, *, expected: BlobRecord, replacement: BlobRecord, max_storage_per_session: int, accepting_proposal_id: UUID | None
    ) -> None:
        """Check fresh replacement prerequisites, without preparing an intent."""
        state = self.__state
        state._require_active()
        self._require_blob_mutation_exclusion(accepting_proposal_id, replacement=True)
        if type(expected) is not BlobRecord or type(replacement) is not BlobRecord:
            raise TypeError("expected and replacement must be exact BlobRecord values")
        if type(max_storage_per_session) is not int or max_storage_per_session < 0:
            raise TypeError("max_storage_per_session must be a non-negative exact integer")
        if str(expected.session_id) != state._session_id or replacement.session_id != expected.session_id:
            raise SessionDerivedCustodyError
        observation = self.inspect_blob_mutation(blob_id=expected.id, tool_name="update_blob")
        if observation.deletion is not None or observation.replacement is not None:
            raise AuditIntegrityError("blob debt changed during fresh replacement admission")
        self._require_blob_replacement_prerequisites(
            expected=expected,
            replacement=replacement,
            max_storage_per_session=max_storage_per_session,
            accepting_proposal_id=accepting_proposal_id,
        )

    @staticmethod
    def _blob_replacement_snapshot(record: BlobRecord) -> BlobSnapshotPayload:
        # One projection for receipts and the replacement ledger: a divergent
        # copy here would let the two snapshots disagree about the same row.
        return blob_record_snapshot_payload(record)

    @staticmethod
    def _blob_replacement_snapshot_record(value: Any) -> BlobRecord:
        expected_keys = {
            "id",
            "session_id",
            "filename",
            "mime_type",
            "size_bytes",
            "content_hash",
            "storage_path",
            "created_at",
            "created_by",
            "source_description",
            "status",
            "creation_modality",
            "created_from_message_id",
            "creating_model_identifier",
            "creating_model_version",
            "creating_provider",
            "creating_composer_skill_hash",
            "creating_arguments_hash",
        }
        if type(value) is not dict or set(value) != expected_keys:
            raise AuditIntegrityError("blob replacement ledger contains malformed metadata snapshot")
        try:
            created_at_raw = value["created_at"]
            if type(created_at_raw) is not str:
                raise TypeError
            return BlobRecord(
                id=UUID(value["id"]),
                session_id=UUID(value["session_id"]),
                filename=value["filename"],
                mime_type=value["mime_type"],
                size_bytes=value["size_bytes"],
                content_hash=value["content_hash"],
                storage_path=value["storage_path"],
                created_at=_ensure_utc(datetime.fromisoformat(created_at_raw)),
                created_by=value["created_by"],
                source_description=value["source_description"],
                status=value["status"],
                creation_modality=CreationModality(value["creation_modality"]),
                created_from_message_id=value["created_from_message_id"],
                creating_model_identifier=value["creating_model_identifier"],
                creating_model_version=value["creating_model_version"],
                creating_provider=value["creating_provider"],
                creating_composer_skill_hash=value["creating_composer_skill_hash"],
                creating_arguments_hash=value["creating_arguments_hash"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AuditIntegrityError("blob replacement ledger contains malformed metadata snapshot") from exc

    def _blob_replacement_plan(self, cleanup: Row[Any]) -> BlobReplacementPlan:
        state = self.__state
        if cleanup.session_id != state._session_id:
            raise AuditIntegrityError("blob replacement ledger escaped fenced session custody")
        old_blob = self._blob_replacement_snapshot_record(cleanup.old_blob_snapshot)
        replacement_blob = self._blob_replacement_snapshot_record(cleanup.replacement_blob_snapshot)
        if cleanup.old_size_bytes != old_blob.size_bytes or cleanup.old_content_hash != old_blob.content_hash:
            raise AuditIntegrityError("blob replacement old explicit evidence disagrees with snapshot")
        if (
            cleanup.replacement_size_bytes != replacement_blob.size_bytes
            or cleanup.replacement_content_hash != replacement_blob.content_hash
        ):
            raise AuditIntegrityError("blob replacement proposed explicit evidence disagrees with snapshot")
        try:
            return BlobReplacementPlan(
                replacement_id=UUID(cleanup.replacement_id),
                blob_id=UUID(cleanup.blob_id),
                session_id=UUID(cleanup.session_id),
                storage_path=cleanup.storage_path,
                staging_path=cleanup.staging_path,
                backup_path=cleanup.backup_path,
                operation_id=cleanup.operation_id,
                operation_epoch=cleanup.operation_epoch,
                operation_kind=SessionOperationKind(cleanup.operation_kind),
                lease_token=cleanup.lease_token,
                owner_instance_id=cleanup.owner_instance_id,
                phase=cleanup.phase,
                old_blob_snapshot_hash=cleanup.old_blob_snapshot_hash,
                replacement_blob_snapshot_hash=cleanup.replacement_blob_snapshot_hash,
                created_at=_ensure_utc(cleanup.created_at),
                updated_at=_ensure_utc(cleanup.updated_at),
                old_blob=old_blob,
                replacement_blob=replacement_blob,
            )
        except (TypeError, ValueError) as exc:
            raise AuditIntegrityError("blob replacement ledger contains malformed durable evidence") from exc

    def _read_blob_replacement_locked(self, *, blob_id: UUID) -> BlobReplacementPlan | None:
        state = self.__state
        state._validate_uuid(blob_id, field_name="blob_id")
        cleanup = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_replacement_cleanups_table)
                .where(
                    blob_replacement_cleanups_table.c.blob_id == str(blob_id),
                    blob_replacement_cleanups_table.c.session_id == state._session_id,
                )
                .with_for_update()
            )
            .one_or_none()
        )
        return self._blob_replacement_plan(cleanup) if cleanup is not None else None

    @staticmethod
    def _blob_replacement_plan_predicates(plan: BlobReplacementPlan) -> tuple[ColumnElement[bool], ...]:
        return (
            blob_replacement_cleanups_table.c.blob_id == str(plan.blob_id),
            blob_replacement_cleanups_table.c.replacement_id == str(plan.replacement_id),
            blob_replacement_cleanups_table.c.session_id == str(plan.session_id),
            blob_replacement_cleanups_table.c.storage_path == plan.storage_path,
            blob_replacement_cleanups_table.c.staging_path == plan.staging_path,
            blob_replacement_cleanups_table.c.backup_path == plan.backup_path,
            blob_replacement_cleanups_table.c.operation_id == plan.operation_id,
            blob_replacement_cleanups_table.c.operation_epoch == plan.operation_epoch,
            blob_replacement_cleanups_table.c.operation_kind == plan.operation_kind.value,
            blob_replacement_cleanups_table.c.lease_token == plan.lease_token,
            blob_replacement_cleanups_table.c.owner_instance_id == plan.owner_instance_id,
            blob_replacement_cleanups_table.c.phase == plan.phase,
            blob_replacement_cleanups_table.c.old_blob_snapshot_hash == plan.old_blob_snapshot_hash,
            blob_replacement_cleanups_table.c.replacement_blob_snapshot_hash == plan.replacement_blob_snapshot_hash,
            blob_replacement_cleanups_table.c.old_size_bytes == plan.old_blob.size_bytes,
            blob_replacement_cleanups_table.c.old_content_hash == plan.old_blob.content_hash,
            blob_replacement_cleanups_table.c.replacement_size_bytes == plan.replacement_blob.size_bytes,
            blob_replacement_cleanups_table.c.replacement_content_hash == plan.replacement_blob.content_hash,
        )

    def _validate_blob_replacement_plan(self, plan: BlobReplacementPlan) -> None:
        if type(plan) is not BlobReplacementPlan:
            raise TypeError("plan must be an exact BlobReplacementPlan")
        if str(plan.session_id) != self.__state._session_id:
            raise AuditIntegrityError("blob replacement plan has mismatched session custody")

    def _require_exact_blob_replacement_locked(self, plan: BlobReplacementPlan) -> BlobReplacementPlan:
        self._validate_blob_replacement_plan(plan)
        cleanup = (
            _resolve_mutation_connection(self.__state._connection_token)
            .execute(select(blob_replacement_cleanups_table).where(and_(*self._blob_replacement_plan_predicates(plan))).with_for_update())
            .one_or_none()
        )
        if cleanup is None:
            raise AuditIntegrityError("blob replacement ledger no longer matches exact plan evidence")
        return self._blob_replacement_plan(cleanup)

    def _require_current_blob_replacement_owner(self, plan: BlobReplacementPlan) -> SessionOperationContext:
        context = self._require_operation_kinds(_BLOB_REPLACEMENT_OPERATION_KINDS)
        if (
            plan.operation_id != context.fence.operation_id
            or plan.operation_epoch != context.fence.operation_epoch
            or plan.operation_kind is not context.operation_kind
            or plan.lease_token != context.fence.lease_token
        ):
            raise AuditIntegrityError("only the exact replacement authority may advance this plan")
        return context

    def prepare_blob_replacement(
        self,
        *,
        replacement_id: UUID,
        expected: BlobRecord,
        replacement: BlobRecord,
        staging_path: str,
        backup_path: str,
        max_storage_per_session: int,
        origin: EffectOrigin,
    ) -> BlobReplacementPlan:
        """Persist one exact replacement intent before any new bytes exist."""
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_REPLACEMENT_OPERATION_KINDS)
        connection = _resolve_mutation_connection(state._connection_token)
        validate_effect_origin(connection, operation_context, origin)
        accepting_proposal_id = origin.proposal_id if type(origin) is ProposalAcceptance else None
        state._validate_uuid(replacement_id, field_name="replacement_id")
        if type(expected) is not BlobRecord or type(replacement) is not BlobRecord:
            raise TypeError("expected and replacement must be exact BlobRecord values")
        if type(staging_path) is not str or not staging_path.strip() or type(backup_path) is not str or not backup_path.strip():
            raise ValueError("replacement staging and backup paths must be nonblank")
        if type(max_storage_per_session) is not int or max_storage_per_session < 0:
            raise TypeError("max_storage_per_session must be a non-negative exact integer")
        if str(expected.session_id) != state._session_id or replacement.session_id != expected.session_id:
            raise SessionDerivedCustodyError

        # Global lock order for the two ledgers is deletion then replacement.
        deletion = self._read_blob_deletion_locked(blob_id=expected.id)
        existing = self._read_blob_replacement_locked(blob_id=expected.id)
        if deletion is not None:
            raise AuditIntegrityError("blob deletion is in progress; replacement cannot be prepared")
        if existing is not None:
            if existing.replacement_id != replacement_id:
                raise AuditIntegrityError("a different blob replacement invocation is already in progress")
            return existing

        self._require_blob_replacement_prerequisites(
            expected=expected,
            replacement=replacement,
            max_storage_per_session=max_storage_per_session,
            accepting_proposal_id=accepting_proposal_id,
        )

        owner_instance_id = connection.execute(
            select(session_operation_fences_table.c.owner_instance_id)
            .where(
                session_operation_fences_table.c.session_id == state._session_id,
                session_operation_fences_table.c.operation_id == operation_context.fence.operation_id,
                session_operation_fences_table.c.operation_epoch == operation_context.fence.operation_epoch,
                session_operation_fences_table.c.operation_kind == operation_context.operation_kind.value,
                session_operation_fences_table.c.lease_token == operation_context.fence.lease_token,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if type(owner_instance_id) is not str or not owner_instance_id.strip():
            raise AuditIntegrityError("current replacement authority has no exact lease owner")
        created_at = state._database_now
        candidate = BlobReplacementPlan(
            replacement_id=replacement_id,
            blob_id=expected.id,
            session_id=expected.session_id,
            storage_path=expected.storage_path,
            staging_path=staging_path,
            backup_path=backup_path,
            operation_id=operation_context.fence.operation_id,
            operation_epoch=operation_context.fence.operation_epoch,
            operation_kind=operation_context.operation_kind,
            lease_token=operation_context.fence.lease_token,
            owner_instance_id=owner_instance_id,
            phase="intent",
            old_blob_snapshot_hash=blob_record_snapshot_hash(expected),
            replacement_blob_snapshot_hash=blob_record_snapshot_hash(replacement),
            created_at=created_at,
            updated_at=created_at,
            old_blob=expected,
            replacement_blob=replacement,
        )
        connection.execute(
            insert(blob_replacement_cleanups_table).values(
                blob_id=str(candidate.blob_id),
                replacement_id=str(candidate.replacement_id),
                session_id=str(candidate.session_id),
                storage_path=candidate.storage_path,
                staging_path=candidate.staging_path,
                backup_path=candidate.backup_path,
                operation_id=candidate.operation_id,
                operation_epoch=candidate.operation_epoch,
                operation_kind=candidate.operation_kind.value,
                lease_token=candidate.lease_token,
                owner_instance_id=candidate.owner_instance_id,
                phase=candidate.phase,
                old_blob_snapshot=self._blob_replacement_snapshot(candidate.old_blob),
                replacement_blob_snapshot=self._blob_replacement_snapshot(candidate.replacement_blob),
                old_blob_snapshot_hash=candidate.old_blob_snapshot_hash,
                replacement_blob_snapshot_hash=candidate.replacement_blob_snapshot_hash,
                old_size_bytes=candidate.old_blob.size_bytes,
                old_content_hash=candidate.old_blob.content_hash,
                replacement_size_bytes=candidate.replacement_blob.size_bytes,
                replacement_content_hash=candidate.replacement_blob.content_hash,
                created_at=candidate.created_at,
                updated_at=candidate.updated_at,
            )
        )
        return candidate

    def read_blob_replacement(self, *, blob_id: UUID) -> BlobReplacementPlan | None:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_DELETION_RECOVERY_OPERATION_KINDS)
        return self._read_blob_replacement_locked(blob_id=blob_id)

    def list_blob_replacements(self) -> tuple[BlobReplacementPlan, ...]:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_DELETION_RECOVERY_OPERATION_KINDS)
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_replacement_cleanups_table)
                .where(blob_replacement_cleanups_table.c.session_id == state._session_id)
                .order_by(blob_replacement_cleanups_table.c.blob_id)
                .with_for_update()
            )
            .all()
        )
        return tuple(self._blob_replacement_plan(row) for row in rows)

    def mark_blob_replacement_staged(self, *, plan: BlobReplacementPlan) -> BlobReplacementPlan:
        state = self.__state
        state._require_active()
        self._require_current_blob_replacement_owner(plan)
        deletion = self._read_blob_deletion_locked(blob_id=plan.blob_id)
        exact = self._require_exact_blob_replacement_locked(plan)
        if deletion is not None:
            raise AuditIntegrityError("blob deletion appeared during replacement staging")
        if exact.phase != "intent":
            raise AuditIntegrityError("only an exact replacement intent can be marked swap pending")
        actual = self._blob_record(state._require_blob(exact.blob_id))
        if actual != exact.old_blob:
            raise AuditIntegrityError("blob metadata changed before replacement staging")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(blob_replacement_cleanups_table)
            .where(and_(*self._blob_replacement_plan_predicates(exact)))
            .values(phase="swap_pending", updated_at=state._database_now)
        )
        if result.rowcount != 1:
            raise AuditIntegrityError("blob replacement intent changed during staging")
        staged = self._read_blob_replacement_locked(blob_id=exact.blob_id)
        if staged is None or staged.phase != "swap_pending":
            raise AuditIntegrityError("blob replacement staging postcondition failed")
        return staged

    def commit_blob_replacement(
        self,
        *,
        plan: BlobReplacementPlan,
        max_storage_per_session: int,
        origin: EffectOrigin,
        effect_arguments: EffectArgumentsDigest,
        on_metadata_commit: Callable[[Connection], None] | None,
    ) -> BlobReplacementPlan:
        """Atomically replace exact blob metadata and record purge obligation."""
        state = self.__state
        state._require_active()
        operation_context = self._require_current_blob_replacement_owner(plan)
        connection = _resolve_mutation_connection(state._connection_token)
        validate_effect_origin(connection, operation_context, origin)
        accepting_proposal_id = origin.proposal_id if type(origin) is ProposalAcceptance else None
        if type(max_storage_per_session) is not int or max_storage_per_session < 0:
            raise TypeError("max_storage_per_session must be a non-negative exact integer")
        deletion = self._read_blob_deletion_locked(blob_id=plan.blob_id)
        exact = self._require_exact_blob_replacement_locked(plan)
        if deletion is not None:
            raise AuditIntegrityError("blob deletion appeared during replacement commit")
        if exact.phase != "swap_pending":
            raise AuditIntegrityError("only an exact swap-pending replacement can commit")
        actual = self._blob_record(state._require_blob(exact.blob_id))
        if actual != exact.old_blob:
            raise AuditIntegrityError("blob metadata changed before replacement commit")
        self._require_blob_replacement_retention_and_quota(
            actual,
            replacement=exact.replacement_blob,
            max_storage_per_session=max_storage_per_session,
            accepting_proposal_id=accepting_proposal_id,
        )
        advanced = connection.execute(
            update(blob_replacement_cleanups_table)
            .where(and_(*self._blob_replacement_plan_predicates(exact)))
            .values(phase="purge_pending", updated_at=state._database_now)
        )
        if advanced.rowcount != 1:
            raise AuditIntegrityError("blob replacement stage changed during commit")
        replacement = exact.replacement_blob
        replaced = connection.execute(
            update(blobs_table)
            .where(
                blobs_table.c.id == str(exact.blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "ready",
                blobs_table.c.custody_operation_id.is_(None),
                blobs_table.c.custody_operation_epoch.is_(None),
                blobs_table.c.custody_operation_kind.is_(None),
            )
            .values(
                size_bytes=replacement.size_bytes,
                content_hash=replacement.content_hash,
                created_by=replacement.created_by,
                creation_modality=replacement.creation_modality.value,
                created_from_message_id=replacement.created_from_message_id,
                creating_model_identifier=replacement.creating_model_identifier,
                creating_model_version=replacement.creating_model_version,
                creating_provider=replacement.creating_provider,
                creating_composer_skill_hash=replacement.creating_composer_skill_hash,
                creating_arguments_hash=replacement.creating_arguments_hash,
            )
        )
        if replaced.rowcount != 1:
            raise AuditIntegrityError("ready blob changed during exact replacement commit")
        if type(origin) is ComposerToolCall:
            if replacement.content_hash is None:
                raise AuditIntegrityError("Committed blob replacement requires a content hash")
            insert_composer_effect_receipt(
                connection,
                context=operation_context,
                origin=origin,
                effect_kind=EffectKind.REPLACE,
                arguments=effect_arguments,
                snapshot=EffectResultSnapshot(str(replacement.id), replacement.content_hash, replacement.size_bytes, "ready"),
            )
        # Keep recoverable sink-stage overhead for an edited generated output; shrinkage is released after backup cleanup.
        growth = max(replacement.size_bytes - actual.size_bytes, 0)
        connection.execute(
            update(output_storage_reservations_table)
            .where(
                output_storage_reservations_table.c.target_path == replacement.storage_path,
                output_storage_reservations_table.c.session_id == state._session_id,
            )
            .values(size_bytes=output_storage_reservations_table.c.size_bytes + growth)
        )
        self._record_applied_blob_proposal_effect(
            accepting_proposal_id=accepting_proposal_id,
            tool_name="update_blob",
            blob_id=exact.blob_id,
            result_blob=replacement,
        )
        committed = self._read_blob_replacement_locked(blob_id=exact.blob_id)
        if committed is None or committed.phase != "purge_pending":
            raise AuditIntegrityError("blob replacement commit ledger postcondition failed")
        if self._blob_record(state._require_blob(exact.blob_id)) != replacement:
            raise AuditIntegrityError("blob replacement commit metadata postcondition failed")
        if on_metadata_commit is not None:
            on_metadata_commit(connection)
        return committed

    def retire_blob_replacement(self, *, plan: BlobReplacementPlan, remaining_output_storage_bytes: int | None = None) -> bool:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        self._validate_blob_replacement_plan(plan)
        deletion = self._read_blob_deletion_locked(blob_id=plan.blob_id)
        if deletion is not None:
            raise AuditIntegrityError("blob deletion appeared during replacement retirement")
        if self._read_blob_replacement_locked(blob_id=plan.blob_id) is None:
            return False
        exact = self._require_exact_blob_replacement_locked(plan)
        if exact.phase != "purge_pending":
            raise AuditIntegrityError("only a purge-pending replacement can retire")
        if self._blob_record(state._require_blob(exact.blob_id)) != exact.replacement_blob:
            raise AuditIntegrityError("replacement retirement requires exact committed metadata")
        self._settle_purged_blob_output_storage(
            target_path=exact.replacement_blob.storage_path, remaining_bytes=remaining_output_storage_bytes
        )
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blob_replacement_cleanups_table).where(and_(*self._blob_replacement_plan_predicates(exact)))
        )
        return result.rowcount == 1

    def abort_blob_replacement(self, *, plan: BlobReplacementPlan) -> bool:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        self._validate_blob_replacement_plan(plan)
        deletion = self._read_blob_deletion_locked(blob_id=plan.blob_id)
        if deletion is not None:
            raise AuditIntegrityError("blob deletion appeared during replacement abort")
        if self._read_blob_replacement_locked(blob_id=plan.blob_id) is None:
            return False
        exact = self._require_exact_blob_replacement_locked(plan)
        if exact.phase not in {"intent", "swap_pending"}:
            raise AuditIntegrityError("a committed blob replacement cannot be aborted")
        if self._blob_record(state._require_blob(exact.blob_id)) != exact.old_blob:
            raise AuditIntegrityError("replacement abort requires exact old metadata")
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blob_replacement_cleanups_table).where(and_(*self._blob_replacement_plan_predicates(exact)))
        )
        return result.rowcount == 1

    def reserve_pending_output_blob(self, *, record: BlobRecord) -> BlobRecord:
        """Reserve a pipeline output under the exact EXECUTE operation."""
        state = self.__state
        state._require_active()
        operation_context = self._require_execute()
        if type(record) is not BlobRecord:
            raise TypeError("record must be an exact BlobRecord")
        if str(record.session_id) != state._session_id:
            raise SessionDerivedCustodyError
        if record.status != "pending" or record.content_hash is not None or record.size_bytes != 0:
            raise AuditIntegrityError("pending output reservation must have zero size and no content hash")
        connection = _resolve_mutation_connection(state._connection_token)
        if connection.execute(select(blobs_table.c.id).where(blobs_table.c.id == str(record.id))).one_or_none() is not None:
            raise AuditIntegrityError("pending output blob identity already exists")
        connection.execute(
            insert(blobs_table).values(
                id=str(record.id),
                session_id=state._session_id,
                filename=record.filename,
                mime_type=record.mime_type,
                size_bytes=0,
                content_hash=None,
                storage_path=record.storage_path,
                created_at=record.created_at,
                created_by=record.created_by,
                source_description=record.source_description,
                status="pending",
                creation_modality=record.creation_modality.value,
                created_from_message_id=record.created_from_message_id,
                creating_model_identifier=record.creating_model_identifier,
                creating_model_version=record.creating_model_version,
                creating_provider=record.creating_provider,
                creating_composer_skill_hash=record.creating_composer_skill_hash,
                creating_arguments_hash=record.creating_arguments_hash,
                custody_operation_id=operation_context.fence.operation_id,
                custody_operation_epoch=operation_context.fence.operation_epoch,
                custody_operation_kind=operation_context.operation_kind.value,
            )
        )
        return self._blob_record(state._require_blob(record.id))

    def finalize_pending_output_blob(
        self,
        *,
        blob_id: UUID,
        status: Literal["ready", "error"],
        size_bytes: int | None,
        content_hash: str | None,
        max_storage_per_session: int,
    ) -> BlobRecord:
        """Finalize the exact EXECUTE operation's unlinked output reservation."""
        state = self.__state
        state._require_active()
        operation_context = self._require_execute()
        row = state._require_blob(blob_id)
        if (
            row.status != "pending"
            or row.custody_operation_id != operation_context.fence.operation_id
            or row.custody_operation_epoch != operation_context.fence.operation_epoch
            or row.custody_operation_kind != operation_context.operation_kind.value
        ):
            raise AuditIntegrityError("output finalization requires its exact pending EXECUTE reservation")
        if status not in {"ready", "error"}:
            raise ValueError("status must be 'ready' or 'error'")
        if type(max_storage_per_session) is not int or max_storage_per_session < 1:
            raise ValueError("max_storage_per_session must be a positive exact integer")
        if status == "ready":
            if type(size_bytes) is not int or size_bytes < 0:
                raise ValueError("ready output size_bytes must be a non-negative exact integer")
            if (
                type(content_hash) is not str
                or len(content_hash) != 64
                or any(character not in "0123456789abcdef" for character in content_hash)
            ):
                raise ValueError("ready output content_hash must be exactly 64 lowercase hexadecimal characters")
        elif size_bytes is not None or content_hash is not None:
            raise ValueError("error output finalization cannot carry size or content hash")
        connection = _resolve_mutation_connection(state._connection_token)
        if status == "ready":
            assert size_bytes is not None
            current_total = session_storage_bytes_on_connection(connection, session_id=state._session_id) - row.size_bytes
            if type(current_total) is not int:
                raise AuditIntegrityError("Tier 1: blob quota total must be an exact integer")
            if current_total + size_bytes > max_storage_per_session:
                from elspeth.contracts.blobs import BlobQuotaExceededError

                raise BlobQuotaExceededError(
                    state._session_id,
                    current_bytes=current_total,
                    limit_bytes=max_storage_per_session,
                )
            RepositoryQuotaAuthority.admit_storage_bytes(
                state._connection_token,
                session_id=state._session_id,
                additional_bytes=size_bytes - row.size_bytes,
                operation="run_output_finalize",
                record=state._quota_exceeded_recorder,
            )
        result = connection.execute(
            update(blobs_table)
            .where(
                blobs_table.c.id == str(blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
            )
            .values(
                status=status,
                size_bytes=size_bytes if status == "ready" else 0,
                content_hash=content_hash if status == "ready" else None,
                custody_operation_id=None,
                custody_operation_epoch=None,
                custody_operation_kind=None,
            )
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError
        return self._blob_record(state._require_blob(blob_id))

    def reserve_blob(
        self,
        *,
        record: BlobRecord,
        max_storage_per_session: int,
        idempotent: bool,
        origin: EffectOrigin,
    ) -> bool:
        """Reserve one pending row inside the exact fenced session UoW."""
        state = self.__state
        state._require_active()
        if type(record) is not BlobRecord:
            raise TypeError("record must be an exact BlobRecord")
        if str(record.session_id) != state._session_id:
            raise SessionDerivedCustodyError
        if record.status != "pending" or record.content_hash is None:
            raise AuditIntegrityError("standalone blob reservation must carry pending metadata and a content hash")
        if type(max_storage_per_session) is not int or max_storage_per_session < 1:
            raise ValueError("max_storage_per_session must be a positive exact integer")
        if type(idempotent) is not bool:
            raise TypeError("idempotent must be an exact bool")
        operation_context = self._require_operation_kinds(_BLOB_CREATION_OPERATION_KINDS)
        connection = _resolve_mutation_connection(state._connection_token)
        validate_blob_creation_origin(connection, operation_context, origin)
        existing = connection.execute(select(blobs_table).where(blobs_table.c.id == str(record.id)).with_for_update()).one_or_none()
        if existing is not None:
            actual = self._blob_record(existing)
            stable_identity_matches = self._blob_stable_identity_mismatch(actual, record) is None
            if not idempotent:
                raise AuditIntegrityError(f"Unexpected duplicate blob id {record.id}")
            mismatch = self._blob_stable_identity_mismatch(actual, record)
            if mismatch is not None:
                raise AuditIntegrityError(f"standalone blob reservation has mismatched {mismatch}")
            if idempotent and actual.status == "ready" and stable_identity_matches:
                if (
                    existing.custody_operation_id is not None
                    or existing.custody_operation_epoch is not None
                    or existing.custody_operation_kind is not None
                ):
                    raise AuditIntegrityError("ready idempotent blob retained transient reservation custody")
                return False
            if (
                idempotent
                and actual.status == "pending"
                and stable_identity_matches
                and existing.custody_operation_id is None
                and existing.custody_operation_epoch is None
                and existing.custody_operation_kind is None
            ):
                adopted = connection.execute(
                    update(blobs_table)
                    .where(
                        blobs_table.c.id == str(record.id),
                        blobs_table.c.session_id == state._session_id,
                        blobs_table.c.status == "pending",
                        blobs_table.c.custody_operation_id.is_(None),
                        blobs_table.c.custody_operation_epoch.is_(None),
                        blobs_table.c.custody_operation_kind.is_(None),
                    )
                    .values(
                        custody_operation_id=operation_context.fence.operation_id,
                        custody_operation_epoch=operation_context.fence.operation_epoch,
                        custody_operation_kind=operation_context.operation_kind.value,
                    )
                )
                if adopted.rowcount != 1:
                    raise SessionDerivedCustodyError
                return False
            if (
                idempotent
                and actual.status == "pending"
                and stable_identity_matches
                and existing.custody_operation_id == operation_context.fence.operation_id
                and existing.custody_operation_epoch == operation_context.fence.operation_epoch
                and existing.custody_operation_kind == operation_context.operation_kind.value
            ):
                return False
            raise AuditIntegrityError("standalone blob reservation identity already exists")
        current_total = session_storage_bytes_on_connection(connection, session_id=state._session_id)
        if type(current_total) is not int:
            raise AuditIntegrityError("Tier 1: blob quota total must be an exact integer")
        if current_total + record.size_bytes > max_storage_per_session:
            from elspeth.contracts.blobs import BlobQuotaExceededError

            raise BlobQuotaExceededError(
                state._session_id,
                current_bytes=current_total,
                limit_bytes=max_storage_per_session,
            )
        RepositoryQuotaAuthority.admit_storage_bytes(
            state._connection_token,
            session_id=state._session_id,
            additional_bytes=record.size_bytes,
            operation="blob_create",
            record=state._quota_exceeded_recorder,
        )
        connection.execute(
            insert(blobs_table).values(
                id=str(record.id),
                session_id=state._session_id,
                filename=record.filename,
                mime_type=record.mime_type,
                size_bytes=record.size_bytes,
                content_hash=record.content_hash,
                storage_path=record.storage_path,
                created_at=record.created_at,
                created_by=record.created_by,
                source_description=record.source_description,
                status="pending",
                creation_modality=record.creation_modality.value,
                created_from_message_id=record.created_from_message_id,
                creating_model_identifier=record.creating_model_identifier,
                creating_model_version=record.creating_model_version,
                creating_provider=record.creating_provider,
                creating_composer_skill_hash=record.creating_composer_skill_hash,
                creating_arguments_hash=record.creating_arguments_hash,
                custody_operation_id=operation_context.fence.operation_id,
                custody_operation_epoch=operation_context.fence.operation_epoch,
                custody_operation_kind=operation_context.operation_kind.value,
            )
        )
        return True

    @staticmethod
    def _blob_stable_identity_mismatch(actual: BlobRecord, expected: BlobRecord) -> str | None:
        """Return the first durable identity field that differs.

        ``created_at`` belongs to the winning reservation and ``status`` is a
        lifecycle field. Every other public record field is identity-bearing
        for idempotent standalone creation.
        """
        identity_projection = (
            ("id", actual.id, expected.id),
            ("session_id", actual.session_id, expected.session_id),
            ("filename", actual.filename, expected.filename),
            ("mime_type", actual.mime_type, expected.mime_type),
            ("size_bytes", actual.size_bytes, expected.size_bytes),
            ("content_hash", actual.content_hash, expected.content_hash),
            ("storage_path", actual.storage_path, expected.storage_path),
            ("created_by", actual.created_by, expected.created_by),
            ("source_description", actual.source_description, expected.source_description),
            ("creation_modality", actual.creation_modality, expected.creation_modality),
            ("created_from_message_id", actual.created_from_message_id, expected.created_from_message_id),
            ("creating_model_identifier", actual.creating_model_identifier, expected.creating_model_identifier),
            ("creating_model_version", actual.creating_model_version, expected.creating_model_version),
            ("creating_provider", actual.creating_provider, expected.creating_provider),
            ("creating_composer_skill_hash", actual.creating_composer_skill_hash, expected.creating_composer_skill_hash),
            ("creating_arguments_hash", actual.creating_arguments_hash, expected.creating_arguments_hash),
        )
        for field_name, actual_value, expected_value in identity_projection:
            if actual_value != expected_value:
                return field_name
        return None

    def mark_blob_ready(
        self,
        *,
        blob_id: UUID,
        origin: EffectOrigin,
        effect_arguments: EffectArgumentsDigest,
    ) -> BlobRecord:
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_CREATION_OPERATION_KINDS)
        connection = _resolve_mutation_connection(state._connection_token)
        validate_blob_creation_origin(connection, operation_context, origin)
        row = state._require_blob(blob_id)
        if row.status == "ready":
            if row.custody_operation_id is not None or row.custody_operation_epoch is not None or row.custody_operation_kind is not None:
                raise AuditIntegrityError("ready idempotent blob retained transient reservation custody")
            return self._blob_record(row)
        if (
            row.status != "pending"
            or row.custody_operation_id != operation_context.fence.operation_id
            or row.custody_operation_epoch != operation_context.fence.operation_epoch
            or row.custody_operation_kind != operation_context.operation_kind.value
        ):
            raise AuditIntegrityError("standalone blob finalization requires its pending reservation")
        result = connection.execute(
            update(blobs_table)
            .where(
                blobs_table.c.id == str(blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
            )
            .values(
                status="ready",
                custody_operation_id=None,
                custody_operation_epoch=None,
                custody_operation_kind=None,
            )
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError
        ready = self._blob_record(state._require_blob(blob_id))
        if type(origin) is ComposerToolCall:
            if ready.content_hash is None:
                raise AuditIntegrityError("Committed ready blob requires a content hash")
            tool_name = origin.binding.tool_name
            if tool_name in {"create_blob", "report_composer_bug"}:
                effect_kind = EffectKind.CREATE
            elif origin.binding.proposal_locator is not None:
                effect_kind = EffectKind.APPROVAL_CUSTODY
            else:
                effect_kind = EffectKind.CUSTODY
            insert_composer_effect_receipt(
                connection,
                context=operation_context,
                origin=origin,
                effect_kind=effect_kind,
                arguments=effect_arguments,
                snapshot=EffectResultSnapshot(str(ready.id), ready.content_hash, ready.size_bytes, "ready"),
            )
        return ready

    def discard_pending_blob(
        self,
        *,
        blob_id: UUID,
    ) -> bool:
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_CREATION_OPERATION_KINDS)
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blobs_table).where(
                blobs_table.c.id == str(blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
            )
        )
        return result.rowcount == 1

    def list_abandoned_blob_reservations(self) -> tuple[BlobCreationObligation, ...]:
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_CREATION_OPERATION_KINDS)
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blobs_table)
                .where(
                    blobs_table.c.session_id == state._session_id,
                    blobs_table.c.status == "pending",
                    blobs_table.c.custody_operation_id.is_not(None),
                    blobs_table.c.custody_operation_epoch.is_not(None),
                    blobs_table.c.custody_operation_kind.is_not(None),
                    ~and_(
                        blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                        blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                        blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
                    ),
                )
                .order_by(blobs_table.c.id)
                .with_for_update()
            )
            .all()
        )
        obligations: list[BlobCreationObligation] = []
        for row in rows:
            try:
                operation_kind = SessionOperationKind(cast(str, row.custody_operation_kind))
            except ValueError as exc:
                raise AuditIntegrityError("pending blob reservation has invalid operation-kind custody") from exc
            if operation_kind is SessionOperationKind.EXECUTE:
                # Pipeline outputs retain their run's ownership until that
                # EXECUTE operation finalizes them. A later COMPOSE create
                # must neither collect their bytes nor reinterpret them as
                # abandoned standalone uploads.
                continue
            if operation_kind not in _BLOB_CREATION_OPERATION_KINDS:
                raise AuditIntegrityError("pending blob reservation has invalid operation-kind custody")
            obligations.append(
                BlobCreationObligation(
                    record=self._blob_record(row),
                    operation_id=cast(str, row.custody_operation_id),
                    operation_epoch=cast(int, row.custody_operation_epoch),
                    operation_kind=operation_kind,
                )
            )
        return tuple(obligations)

    def retire_abandoned_blob_reservation(self, *, obligation: BlobCreationObligation) -> bool:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_CREATION_OPERATION_KINDS)
        if type(obligation) is not BlobCreationObligation or str(obligation.record.session_id) != state._session_id:
            raise AuditIntegrityError("abandoned blob reservation has mismatched custody")
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blobs_table).where(
                blobs_table.c.id == str(obligation.record.id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == obligation.operation_id,
                blobs_table.c.custody_operation_epoch == obligation.operation_epoch,
                blobs_table.c.custody_operation_kind == obligation.operation_kind.value,
            )
        )
        return result.rowcount == 1

    @staticmethod
    def _blob_deletion_plan_predicates(plan: BlobDeletionPlan) -> tuple[ColumnElement[bool], ...]:
        """Bind a ledger mutation to every durable item of delete evidence."""
        return (
            blob_deletion_cleanups_table.c.blob_id == str(plan.blob_id),
            blob_deletion_cleanups_table.c.session_id == str(plan.session_id),
            blob_deletion_cleanups_table.c.storage_path == plan.storage_path,
            blob_deletion_cleanups_table.c.tombstone_path == plan.tombstone_path,
            blob_deletion_cleanups_table.c.operation_id == plan.operation_id,
            blob_deletion_cleanups_table.c.operation_epoch == plan.operation_epoch,
            blob_deletion_cleanups_table.c.operation_kind == plan.operation_kind.value,
            blob_deletion_cleanups_table.c.phase == plan.phase,
            blob_deletion_cleanups_table.c.blob_snapshot_hash == plan.blob_snapshot_hash,
            blob_deletion_cleanups_table.c.expected_file_present == plan.expected_file_present,
            blob_deletion_cleanups_table.c.expected_file_size == plan.expected_file_size,
            blob_deletion_cleanups_table.c.expected_file_hash == plan.expected_file_hash,
        )

    def _validate_blob_deletion_plan(self, plan: BlobDeletionPlan) -> None:
        if type(plan) is not BlobDeletionPlan:
            raise TypeError("plan must be an exact BlobDeletionPlan")
        if str(plan.session_id) != self.__state._session_id:
            raise AuditIntegrityError("blob deletion plan has mismatched session custody")

    def _blob_deletion_plan(self, cleanup: Row[Any]) -> BlobDeletionPlan:
        state = self.__state
        if cleanup.session_id != state._session_id:
            raise AuditIntegrityError("blob deletion ledger escaped fenced session custody")
        try:
            operation_kind = SessionOperationKind(cleanup.operation_kind)
        except ValueError as exc:
            raise AuditIntegrityError("blob deletion ledger has an invalid operation kind") from exc
        if operation_kind not in _BLOB_DELETION_OPERATION_KINDS:
            raise AuditIntegrityError("ordinary blob deletion cannot adopt SESSION_FORK cleanup authority")
        blob_row = (
            _resolve_mutation_connection(state._connection_token)
            .execute(select(blobs_table).where(blobs_table.c.id == cleanup.blob_id).with_for_update())
            .one_or_none()
        )
        if blob_row is not None and blob_row.session_id != state._session_id:
            raise AuditIntegrityError("blob deletion ledger identity was rebound outside session custody")
        blob = self._blob_record(blob_row) if blob_row is not None else None
        try:
            plan = BlobDeletionPlan(
                blob_id=UUID(cleanup.blob_id),
                session_id=UUID(cleanup.session_id),
                storage_path=cleanup.storage_path,
                tombstone_path=cleanup.tombstone_path,
                operation_id=cleanup.operation_id,
                operation_epoch=cleanup.operation_epoch,
                operation_kind=operation_kind,
                phase=cleanup.phase,
                blob_snapshot_hash=cleanup.blob_snapshot_hash,
                expected_file_present=cleanup.expected_file_present,
                expected_file_size=cleanup.expected_file_size,
                expected_file_hash=cleanup.expected_file_hash,
                created_at=_ensure_utc(cleanup.created_at),
                updated_at=_ensure_utc(cleanup.updated_at),
                blob=blob,
            )
        except (TypeError, ValueError) as exc:
            raise AuditIntegrityError("blob deletion ledger contains malformed durable evidence") from exc
        if plan.phase == "purge_pending":
            if blob is not None:
                raise AuditIntegrityError("purge-pending deletion still has live blob metadata")
        elif blob is None or blob_record_snapshot_hash(blob) != plan.blob_snapshot_hash:
            raise AuditIntegrityError("uncommitted blob deletion requires exact live metadata before recovery")
        return plan

    def _read_blob_deletion_locked(self, *, blob_id: UUID) -> BlobDeletionPlan | None:
        state = self.__state
        state._validate_uuid(blob_id, field_name="blob_id")
        cleanup = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_deletion_cleanups_table)
                .where(
                    blob_deletion_cleanups_table.c.blob_id == str(blob_id),
                    blob_deletion_cleanups_table.c.session_id == state._session_id,
                )
                .with_for_update()
            )
            .one_or_none()
        )
        return self._blob_deletion_plan(cleanup) if cleanup is not None else None

    def _require_exact_blob_deletion_locked(self, plan: BlobDeletionPlan) -> BlobDeletionPlan:
        self._validate_blob_deletion_plan(plan)
        cleanup = (
            _resolve_mutation_connection(self.__state._connection_token)
            .execute(select(blob_deletion_cleanups_table).where(and_(*self._blob_deletion_plan_predicates(plan))).with_for_update())
            .one_or_none()
        )
        if cleanup is None:
            raise AuditIntegrityError("blob deletion ledger no longer matches the exact plan evidence")
        return self._blob_deletion_plan(cleanup)

    def _in_progress_session_fork_operation_id(self) -> str | None:
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        receipt_operation_id = connection.execute(
            select(session_operation_receipts_table.c.operation_id)
            .where(
                session_operation_receipts_table.c.session_id == state._session_id,
                session_operation_receipts_table.c.kind == SessionOperationKind.SESSION_FORK.value,
                session_operation_receipts_table.c.status == "in_progress",
                session_operation_receipts_table.c.lease_expires_at > state._database_now,
            )
            .order_by(session_operation_receipts_table.c.operation_id)
            .limit(1)
        ).scalar_one_or_none()
        if receipt_operation_id is not None:
            return str(receipt_operation_id)
        operation_id = connection.execute(
            select(session_operation_fences_table.c.operation_id)
            .where(
                session_operation_fences_table.c.session_id == state._session_id,
                session_operation_fences_table.c.operation_kind == SessionOperationKind.SESSION_FORK.value,
                session_operation_fences_table.c.released_at.is_(None),
                session_operation_fences_table.c.lease_expires_at > state._database_now,
            )
            .limit(1)
        ).scalar_one_or_none()
        return str(operation_id) if operation_id is not None else None

    def _require_blob_deletion_retention_clear(
        self,
        blob: BlobRecord,
        *,
        accepting_proposal_id: UUID | None,
        accepting_tool_name: str | None = None,
    ) -> None:
        """Check every relational retention edge inside the fenced UoW."""
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        blob_id = str(blob.id)

        fork_operation_id = self._in_progress_session_fork_operation_id()
        if fork_operation_id is not None:
            raise BlobInProgressForkError(blob_id, operation_id=fork_operation_id)

        if in_composer_turn(connection, state._operation_context):
            from elspeth.web.composer.tools.blobs import _state_references_blob
            from elspeth.web.sessions.converters import composition_record_from_row, state_from_committed_record

            # Without the writer context the selector reads the published version, even mid-turn.
            states = composition_states_table
            head = connection.execute(
                select(states).where(states.c.session_id == state._session_id, states.c.id == selected_state_id(state._session_id))
            ).one_or_none()
            if head is not None and _state_references_blob(
                state_from_committed_record(composition_record_from_row(head)), blob_id, blob.storage_path
            ):
                raise BlobStateError(
                    blob_id, message="The saved pipeline uses this file. Use create_blob for the new content and connect the new file."
                )

        proposal_id = pending_proposal_reference_id(
            connection,
            session_id=state._session_id,
            blob_id=blob_id,
            accepting_proposal_id=str(accepting_proposal_id) if accepting_proposal_id is not None else None,
            accepting_tool_name=accepting_tool_name,
        )
        if proposal_id is not None:
            raise BlobPendingProposalError(blob_id, proposal_id=proposal_id)

        active_link = connection.execute(
            select(blob_run_links_table.c.run_id)
            .join(runs_table, blob_run_links_table.c.run_id == runs_table.c.id)
            .where(
                blob_run_links_table.c.blob_id == blob_id,
                runs_table.c.status.in_(("pending", "running")),
            )
            .order_by(blob_run_links_table.c.run_id)
            .limit(1)
        ).one_or_none()
        if active_link is not None:
            raise BlobActiveRunError(blob_id, run_id=active_link.run_id)

        active_runs = connection.execute(
            select(*_ACTIVE_RUN_COMPOSITION_COLUMNS)
            .join(composition_states_table, runs_table.c.state_id == composition_states_table.c.id)
            .where(
                runs_table.c.session_id == state._session_id,
                runs_table.c.status.in_(("pending", "running")),
            )
            .order_by(runs_table.c.id)
        ).all()
        for active_run in active_runs:
            try:
                pipeline = pipeline_dict_from_record(_active_run_state_record(active_run))
            except AuditIntegrityError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise AuditIntegrityError("Tier 1: active run composition cannot be reconstructed") from exc
            if _composition_references_blob(pipeline, blob_id, blob.storage_path):
                raise BlobActiveRunError(blob_id, run_id=active_run.run_id)

    def _record_applied_blob_proposal_effect(
        self,
        *,
        accepting_proposal_id: UUID | None,
        tool_name: Literal["update_blob", "delete_blob"],
        blob_id: UUID,
        result_blob: BlobRecord,
    ) -> None:
        """Write one exact receipt in the blob metadata commit transaction."""
        if accepting_proposal_id is None:
            return
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        proposal = connection.execute(
            select(composition_proposals_table).where(
                composition_proposals_table.c.id == str(accepting_proposal_id),
                composition_proposals_table.c.session_id == state._session_id,
            )
        ).one_or_none()
        if proposal is None:
            raise AuditIntegrityError("Tier 1: blob effect receipt proposal is missing or cross-session")
        if proposal.status != "pending" or proposal.tool_name != tool_name:
            raise AuditIntegrityError("Tier 1: blob effect receipt proposal is not the exact pending mutation")
        arguments_hash = proposal_blob_arguments_hash(
            tool_name=tool_name,
            arguments=proposal.arguments_json,
            blob_id=str(blob_id),
        )
        result_blob_snapshot = blob_record_snapshot_payload(result_blob)
        existing = connection.execute(
            select(proposal_blob_effect_receipts_table.c.proposal_id).where(
                proposal_blob_effect_receipts_table.c.proposal_id == str(accepting_proposal_id),
                proposal_blob_effect_receipts_table.c.session_id == state._session_id,
            )
        ).one_or_none()
        if existing is not None:
            raise AuditIntegrityError("Tier 1: blob proposal effect already has a durable receipt")
        connection.execute(
            insert(proposal_blob_effect_receipts_table).values(
                proposal_id=str(accepting_proposal_id),
                session_id=state._session_id,
                tool_name=tool_name,
                blob_id=str(blob_id),
                arguments_hash=arguments_hash,
                result_blob_snapshot=result_blob_snapshot,
                result_blob_snapshot_hash=stable_hash(result_blob_snapshot),
                accepted_event_id=None,
                created_at=state._database_now,
                accepted_at=None,
            )
        )

    def _require_blob_deletion_prerequisites(
        self,
        *,
        blob: BlobRecord,
        blob_snapshot_hash: str,
        expected_file_present: bool,
        expected_file_size: int | None,
        expected_file_hash: str | None,
        accepting_proposal_id: UUID | None,
    ) -> None:
        self._require_blob_deletion_retention_clear(
            blob,
            accepting_proposal_id=accepting_proposal_id,
            accepting_tool_name="delete_blob" if accepting_proposal_id is not None else None,
        )
        if blob_record_snapshot_hash(blob) != blob_snapshot_hash:
            raise AuditIntegrityError("blob metadata changed before deletion intent admission")
        if expected_file_present:
            if expected_file_size != blob.size_bytes:
                raise AuditIntegrityError("blob deletion file size evidence does not match metadata")
            if blob.content_hash is not None and expected_file_hash != blob.content_hash:
                raise AuditIntegrityError("blob deletion file hash evidence does not match metadata")
        elif expected_file_size is not None or expected_file_hash is not None:
            raise AuditIntegrityError("absent blob deletion file evidence cannot carry size or hash")
        BlobDeletionPlan.require_file_evidence(expected_file_present, expected_file_size, expected_file_hash)

    def admit_blob_deletion(
        self,
        *,
        expected: BlobRecord,
        expected_file_present: bool,
        expected_file_size: int | None,
        expected_file_hash: str | None,
        accepting_proposal_id: UUID | None,
    ) -> None:
        """Check exact observed deletion evidence without creating a ledger."""
        state = self.__state
        state._require_active()
        self._require_blob_mutation_exclusion(accepting_proposal_id, replacement=False)
        if type(expected) is not BlobRecord:
            raise TypeError("expected must be an exact BlobRecord")
        if str(expected.session_id) != state._session_id:
            raise SessionDerivedCustodyError
        observation = self.inspect_blob_mutation(blob_id=expected.id, tool_name="delete_blob")
        if observation.deletion is not None or observation.replacement is not None:
            raise AuditIntegrityError("blob debt changed during fresh deletion admission")
        blob = self._blob_record(state._require_blob(expected.id))
        self._require_blob_deletion_prerequisites(
            blob=blob,
            blob_snapshot_hash=blob_record_snapshot_hash(expected),
            expected_file_present=expected_file_present,
            expected_file_size=expected_file_size,
            expected_file_hash=expected_file_hash,
            accepting_proposal_id=accepting_proposal_id,
        )

    def prepare_blob_deletion(
        self,
        *,
        blob_id: UUID,
        tombstone_path: str,
        blob_snapshot_hash: str,
        expected_file_present: bool,
        expected_file_size: int | None,
        expected_file_hash: str | None,
        origin: EffectOrigin,
    ) -> BlobDeletionPlan:
        """Persist an exact delete intent after relational admission checks."""
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_DELETION_OPERATION_KINDS)
        validate_effect_origin(_resolve_mutation_connection(state._connection_token), operation_context, origin)
        accepting_proposal_id = origin.proposal_id if type(origin) is ProposalAcceptance else None
        state._validate_uuid(blob_id, field_name="blob_id")

        existing = self._read_blob_deletion_locked(blob_id=blob_id)
        replacement = self._read_blob_replacement_locked(blob_id=blob_id)
        if replacement is not None:
            raise AuditIntegrityError("blob replacement is in progress; deletion cannot be prepared")
        if existing is not None:
            return existing

        blob = self._blob_record(state._require_blob(blob_id))
        self._require_blob_deletion_prerequisites(
            blob=blob,
            blob_snapshot_hash=blob_snapshot_hash,
            expected_file_present=expected_file_present,
            expected_file_size=expected_file_size,
            expected_file_hash=expected_file_hash,
            accepting_proposal_id=accepting_proposal_id,
        )
        if type(origin) is ComposerToolCall and blob.content_hash is None and not expected_file_present and blob.size_bytes != 0:
            raise AuditIntegrityError("Composer blob deletion with no file or hash requires zero recorded bytes")
        created_at = state._database_now
        candidate = BlobDeletionPlan(
            blob_id=blob_id,
            session_id=UUID(state._session_id),
            storage_path=blob.storage_path,
            tombstone_path=tombstone_path,
            operation_id=operation_context.fence.operation_id,
            operation_epoch=operation_context.fence.operation_epoch,
            operation_kind=operation_context.operation_kind,
            phase="intent",
            blob_snapshot_hash=blob_snapshot_hash,
            expected_file_present=expected_file_present,
            expected_file_size=expected_file_size,
            expected_file_hash=expected_file_hash,
            created_at=created_at,
            updated_at=created_at,
            blob=blob,
        )
        _resolve_mutation_connection(state._connection_token).execute(
            insert(blob_deletion_cleanups_table).values(
                blob_id=str(candidate.blob_id),
                session_id=str(candidate.session_id),
                storage_path=candidate.storage_path,
                tombstone_path=candidate.tombstone_path,
                operation_id=candidate.operation_id,
                operation_epoch=candidate.operation_epoch,
                operation_kind=candidate.operation_kind.value,
                phase=candidate.phase,
                blob_snapshot_hash=candidate.blob_snapshot_hash,
                expected_file_present=candidate.expected_file_present,
                expected_file_size=candidate.expected_file_size,
                expected_file_hash=candidate.expected_file_hash,
                created_at=candidate.created_at,
                updated_at=candidate.updated_at,
            )
        )
        return candidate

    def read_blob_deletion(self, *, blob_id: UUID) -> BlobDeletionPlan | None:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_DELETION_RECOVERY_OPERATION_KINDS)
        return self._read_blob_deletion_locked(blob_id=blob_id)

    def read_atomic_blob_deletion(self, *, blob_id: UUID) -> BlobAtomicDeletionObligation | None:
        """Admit only the current atomic producer's all-NULL evidence schema."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        state._validate_uuid(blob_id, field_name="blob_id")
        connection = _resolve_mutation_connection(state._connection_token)
        cleanup = connection.execute(
            select(blob_deletion_cleanups_table)
            .where(
                blob_deletion_cleanups_table.c.blob_id == str(blob_id),
                blob_deletion_cleanups_table.c.session_id == state._session_id,
            )
            .with_for_update()
        ).one_or_none()
        if cleanup is None:
            return None
        if any(
            value is not None
            for value in (
                cleanup.operation_id,
                cleanup.operation_epoch,
                cleanup.operation_kind,
                cleanup.phase,
                cleanup.blob_snapshot_hash,
                cleanup.expected_file_present,
                cleanup.expected_file_size,
                cleanup.expected_file_hash,
            )
        ):
            # Qualified evidence must validate completely; a partially populated
            # row is neither producer's schema and cannot acquire atomic authority.
            self._blob_deletion_plan(cleanup)
            return None
        if connection.execute(select(blobs_table.c.id).where(blobs_table.c.id == str(blob_id)).with_for_update()).first() is not None:
            raise AuditIntegrityError("atomic blob deletion obligation still has live blob metadata")
        try:
            return BlobAtomicDeletionObligation(
                blob_id=UUID(cleanup.blob_id),
                session_id=UUID(cleanup.session_id),
                storage_path=cleanup.storage_path,
                tombstone_path=cleanup.tombstone_path,
                created_at=_ensure_utc(cleanup.created_at),
                updated_at=_ensure_utc(cleanup.updated_at),
            )
        except (TypeError, ValueError) as exc:
            raise AuditIntegrityError("atomic blob deletion obligation contains malformed durable evidence") from exc

    def retire_atomic_blob_deletion(
        self, *, obligation: BlobAtomicDeletionObligation, remaining_output_storage_bytes: int | None = None
    ) -> bool:
        """Retire exact atomic evidence through the successor's live authority."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        if type(obligation) is not BlobAtomicDeletionObligation:
            raise TypeError("obligation must be an exact BlobAtomicDeletionObligation")
        if str(obligation.session_id) != state._session_id:
            raise AuditIntegrityError("atomic blob deletion obligation has mismatched session custody")
        exact = self.read_atomic_blob_deletion(blob_id=obligation.blob_id)
        if exact is None:
            # Distinguish completed retirement from replacement by a phased plan.
            if self._read_blob_deletion_locked(blob_id=obligation.blob_id) is not None:
                raise AuditIntegrityError("atomic blob deletion obligation was replaced by qualified evidence")
            live_blob = (
                _resolve_mutation_connection(state._connection_token)
                .execute(select(blobs_table.c.id).where(blobs_table.c.id == str(obligation.blob_id)).with_for_update())
                .first()
            )
            if live_blob is not None:
                raise AuditIntegrityError("retired atomic blob deletion identity has live metadata")
            return False
        if exact != obligation:
            raise AuditIntegrityError("atomic blob deletion obligation no longer matches exact evidence")
        self._settle_purged_blob_output_storage(target_path=obligation.storage_path, remaining_bytes=remaining_output_storage_bytes)
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blob_deletion_cleanups_table).where(
                blob_deletion_cleanups_table.c.blob_id == str(obligation.blob_id),
                blob_deletion_cleanups_table.c.session_id == state._session_id,
                blob_deletion_cleanups_table.c.storage_path == obligation.storage_path,
                blob_deletion_cleanups_table.c.tombstone_path == obligation.tombstone_path,
                blob_deletion_cleanups_table.c.created_at == obligation.created_at,
                blob_deletion_cleanups_table.c.updated_at == obligation.updated_at,
                blob_deletion_cleanups_table.c.operation_id.is_(None),
                blob_deletion_cleanups_table.c.operation_epoch.is_(None),
                blob_deletion_cleanups_table.c.operation_kind.is_(None),
                blob_deletion_cleanups_table.c.phase.is_(None),
                blob_deletion_cleanups_table.c.blob_snapshot_hash.is_(None),
                blob_deletion_cleanups_table.c.expected_file_present.is_(None),
                blob_deletion_cleanups_table.c.expected_file_size.is_(None),
                blob_deletion_cleanups_table.c.expected_file_hash.is_(None),
            )
        )
        return result.rowcount == 1

    def list_blob_deletions(self) -> tuple[BlobDeletionPlan, ...]:
        """List ordinary durable deletion obligations for current recovery."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_DELETION_RECOVERY_OPERATION_KINDS)
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_deletion_cleanups_table)
                .where(
                    blob_deletion_cleanups_table.c.session_id == state._session_id,
                    blob_deletion_cleanups_table.c.operation_kind != SessionOperationKind.SESSION_FORK.value,
                )
                .order_by(blob_deletion_cleanups_table.c.blob_id)
                .with_for_update()
            )
            .all()
        )
        return tuple(self._blob_deletion_plan(row) for row in rows)

    def mark_blob_deletion_staged(self, *, plan: BlobDeletionPlan) -> BlobDeletionPlan:
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_DELETION_OPERATION_KINDS)
        exact = self._require_exact_blob_deletion_locked(plan)
        if exact.phase != "intent" or exact.blob is None:
            raise AuditIntegrityError("only a live exact deletion intent can be marked staged")
        if blob_record_snapshot_hash(exact.blob) != exact.blob_snapshot_hash:
            raise AuditIntegrityError("blob metadata changed before deletion staging")
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(blob_deletion_cleanups_table)
            .where(and_(*self._blob_deletion_plan_predicates(exact)))
            .values(phase="staged", updated_at=state._database_now)
        )
        if result.rowcount != 1:
            raise AuditIntegrityError("blob deletion intent changed during staging")
        staged = self._read_blob_deletion_locked(blob_id=exact.blob_id)
        if staged is None or staged.phase != "staged":
            raise AuditIntegrityError("blob deletion staged postcondition failed")
        return staged

    def commit_blob_deletion(
        self,
        *,
        plan: BlobDeletionPlan,
        origin: EffectOrigin,
    ) -> BlobDeletionPlan:
        """Atomically remove exact blob metadata and record purge obligation."""
        state = self.__state
        state._require_active()
        operation_context = self._require_operation_kinds(_BLOB_DELETION_OPERATION_KINDS)
        connection = _resolve_mutation_connection(state._connection_token)
        validate_effect_origin(connection, operation_context, origin)
        accepting_proposal_id = origin.proposal_id if type(origin) is ProposalAcceptance else None
        exact = self._require_exact_blob_deletion_locked(plan)
        replacement = self._read_blob_replacement_locked(blob_id=plan.blob_id)
        if replacement is not None:
            raise AuditIntegrityError("blob replacement appeared during deletion commit")
        if exact.phase != "staged" or exact.blob is None:
            raise AuditIntegrityError("only a live exact staged deletion can commit")
        if blob_record_snapshot_hash(exact.blob) != exact.blob_snapshot_hash:
            raise AuditIntegrityError("blob metadata changed before deletion commit")
        self._require_blob_deletion_retention_clear(
            exact.blob,
            accepting_proposal_id=accepting_proposal_id,
            accepting_tool_name="delete_blob" if accepting_proposal_id is not None else None,
        )
        advanced = connection.execute(
            update(blob_deletion_cleanups_table)
            .where(and_(*self._blob_deletion_plan_predicates(exact)))
            .values(phase="purge_pending", updated_at=state._database_now)
        )
        if advanced.rowcount != 1:
            raise AuditIntegrityError("blob deletion stage changed during commit")
        deleted = connection.execute(
            delete(blobs_table).where(
                blobs_table.c.id == str(exact.blob_id),
                blobs_table.c.session_id == state._session_id,
            )
        )
        if deleted.rowcount != 1:
            raise AuditIntegrityError("blob left session custody during deletion commit")
        if type(origin) is ComposerToolCall:
            # Present files always carry observed digest evidence, even when
            # the catalog has no hash. Only a verified absent file can lack both.
            digest = exact.blob.content_hash if exact.blob.content_hash is not None else exact.expected_file_hash
            insert_composer_effect_receipt(
                connection,
                context=operation_context,
                origin=origin,
                effect_kind=EffectKind.DELETE,
                arguments=EffectArgumentsDigest.delete_blob(blob_id=exact.blob_id),
                snapshot=EffectResultSnapshot(str(exact.blob_id), digest, exact.blob.size_bytes, "deleted"),
            )
        self._record_applied_blob_proposal_effect(
            accepting_proposal_id=accepting_proposal_id,
            tool_name="delete_blob",
            blob_id=exact.blob_id,
            result_blob=exact.blob,
        )
        committed = self._read_blob_deletion_locked(blob_id=exact.blob_id)
        if committed is None or committed.phase != "purge_pending" or committed.blob is not None:
            raise AuditIntegrityError("blob deletion commit postcondition failed")
        return committed

    def _settle_purged_blob_output_storage(self, *, target_path: str, remaining_bytes: int | None) -> None:
        """Reclaim measured capacity only after physical cleanup completes."""
        state = self.__state
        connection = _resolve_mutation_connection(state._connection_token)
        reservation = connection.execute(
            select(output_storage_reservations_table).where(output_storage_reservations_table.c.target_path == target_path)
        ).one_or_none()
        if reservation is None:
            return
        if reservation.session_id != state._session_id:
            raise SessionDerivedCustodyError
        if type(remaining_bytes) is not int or remaining_bytes < 0:
            raise AuditIntegrityError("output reservation retirement requires measured remaining physical bytes")
        blob_size = connection.execute(
            select(blobs_table.c.size_bytes).where(blobs_table.c.storage_path == target_path)
        ).scalar_one_or_none()
        if remaining_bytes > max(reservation.size_bytes, 0 if blob_size is None else blob_size):
            raise AuditIntegrityError("purged output gained unreserved physical bytes")
        predicate = (
            output_storage_reservations_table.c.target_path == target_path,
            output_storage_reservations_table.c.session_id == state._session_id,
        )
        if remaining_bytes:
            connection.execute(update(output_storage_reservations_table).where(*predicate).values(size_bytes=remaining_bytes))
        else:
            connection.execute(delete(output_storage_reservations_table).where(*predicate))

    def retire_blob_deletion(self, *, plan: BlobDeletionPlan, remaining_output_storage_bytes: int | None = None) -> bool:
        """Retire exact cleanup evidence after the caller settles filesystem state."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        self._validate_blob_deletion_plan(plan)
        if self._read_blob_deletion_locked(blob_id=plan.blob_id) is None:
            return False
        exact = self._require_exact_blob_deletion_locked(plan)
        if exact.phase == "purge_pending":
            if exact.blob is not None:
                raise AuditIntegrityError("purge-pending deletion still has live blob metadata")
            self._settle_purged_blob_output_storage(target_path=plan.storage_path, remaining_bytes=remaining_output_storage_bytes)
        else:
            if exact.blob is None or blob_record_snapshot_hash(exact.blob) != exact.blob_snapshot_hash:
                raise AuditIntegrityError("uncommitted deletion cannot retire without exact live metadata")
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blob_deletion_cleanups_table).where(and_(*self._blob_deletion_plan_predicates(exact)))
        )
        return result.rowcount == 1

    def abort_blob_deletion(self, *, plan: BlobDeletionPlan) -> bool:
        """Abort an exact uncommitted plan after the caller restores live bytes."""
        state = self.__state
        state._require_active()
        self._require_operation_kinds(_BLOB_RECOVERY_WRITE_OPERATION_KINDS)
        self._validate_blob_deletion_plan(plan)
        if self._read_blob_deletion_locked(blob_id=plan.blob_id) is None:
            return False
        exact = self._require_exact_blob_deletion_locked(plan)
        if exact.phase not in {"intent", "staged"}:
            raise AuditIntegrityError("a committed blob deletion cannot be aborted")
        if exact.blob is None or blob_record_snapshot_hash(exact.blob) != exact.blob_snapshot_hash:
            raise AuditIntegrityError("blob deletion abort requires exact live metadata")
        result = _resolve_mutation_connection(state._connection_token).execute(
            delete(blob_deletion_cleanups_table).where(and_(*self._blob_deletion_plan_predicates(exact)))
        )
        return result.rowcount == 1

    def insert_blob_run_link(
        self,
        *,
        blob_id: UUID,
        run_id: UUID,
        direction: BlobRunLinkDirection,
    ) -> bool:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        state._require_blob(blob_id)
        direction = self._validate_link_direction(direction)
        predicate = and_(
            blob_run_links_table.c.blob_id == str(blob_id),
            blob_run_links_table.c.run_id == str(run_id),
            blob_run_links_table.c.direction == direction,
        )
        connection = _resolve_mutation_connection(state._connection_token)
        if connection.execute(select(blob_run_links_table.c.blob_id).where(predicate)).one_or_none() is not None:
            return False
        connection.execute(insert(blob_run_links_table).values(blob_id=str(blob_id), run_id=str(run_id), direction=direction))
        return True

    def list_blob_run_links(self, *, blob_id: UUID) -> tuple[BlobRunLinkRecord, ...]:
        state = self.__state
        state._require_active()
        state._require_blob(blob_id)
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_run_links_table)
                .where(blob_run_links_table.c.blob_id == str(blob_id))
                .order_by(blob_run_links_table.c.run_id, blob_run_links_table.c.direction)
            )
            .all()
        )
        records: list[BlobRunLinkRecord] = []
        for row in rows:
            state._require_run(UUID(row.run_id))
            if row.direction not in BLOB_RUN_LINK_DIRECTIONS:
                raise AuditIntegrityError(
                    f"Tier 1: blob_run_links.direction is {row.direction!r}, expected one of {sorted(BLOB_RUN_LINK_DIRECTIONS)}"
                )
            records.append(
                BlobRunLinkRecord(
                    blob_id=UUID(row.blob_id),
                    run_id=UUID(row.run_id),
                    direction=cast(BlobRunLinkDirection, row.direction),
                )
            )
        return tuple(records)

    def list_run_output_blobs(self, *, run_id: UUID) -> tuple[BlobRecord, ...]:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        blob_ids = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blob_run_links_table.c.blob_id)
                .where(
                    blob_run_links_table.c.run_id == str(run_id),
                    blob_run_links_table.c.direction == "output",
                )
                .order_by(blob_run_links_table.c.blob_id)
            )
            .scalars()
        )
        return tuple(self._blob_record(state._require_blob(UUID(blob_id))) for blob_id in blob_ids)

    def _adopt_pending_run_outputs(self, *, run_id: UUID) -> None:
        """Move linked pending outputs with their run under the fresh EXECUTE fence."""
        state = self.__state
        state._require_active()
        context = self._require_execute()
        run = state._require_run(run_id)
        conn = _resolve_mutation_connection(state._connection_token)
        rows = conn.execute(
            select(blobs_table)
            .join(blob_run_links_table, blob_run_links_table.c.blob_id == blobs_table.c.id)
            .where(
                blob_run_links_table.c.run_id == str(run_id),
                blob_run_links_table.c.direction == "output",
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
            )
            .with_for_update()
        ).all()
        previous_operation_ids = {row.custody_operation_id for row in rows}
        if len(previous_operation_ids) > 1:
            raise AuditIntegrityError("Pending outputs disagree about their previous EXECUTE owner")
        for row in rows:
            if run.owner_epoch is None or row.custody_operation_epoch != run.owner_epoch or row.custody_operation_kind != "execute":
                raise AuditIntegrityError("Pending output custody does not match its run owner")
            conn.execute(
                update(blobs_table)
                .where(blobs_table.c.id == row.id)
                .values(
                    custody_operation_id=context.fence.operation_id,
                    custody_operation_epoch=context.fence.operation_epoch,
                    custody_operation_kind=context.operation_kind.value,
                )
            )

    def list_pending_run_output_blobs(self, *, run_id: UUID) -> tuple[BlobRecord, ...]:
        state = self.__state
        state._require_active()
        operation_context = self._require_execute()
        state._require_run(run_id)
        rows = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blobs_table)
                .join(blob_run_links_table, blob_run_links_table.c.blob_id == blobs_table.c.id)
                .where(
                    blob_run_links_table.c.run_id == str(run_id),
                    blob_run_links_table.c.direction == "output",
                    blobs_table.c.session_id == state._session_id,
                    blobs_table.c.status == "pending",
                )
                .order_by(blobs_table.c.id)
            )
            .all()
        )
        for row in rows:
            if (
                row.custody_operation_id != operation_context.fence.operation_id
                or row.custody_operation_epoch != operation_context.fence.operation_epoch
                or row.custody_operation_kind != operation_context.operation_kind.value
            ):
                raise AuditIntegrityError("pending run output is not owned by the exact EXECUTE operation")
        return tuple(self._blob_record(row) for row in rows)

    def _require_pending_run_output(self, *, run_id: UUID, blob_id: UUID) -> Row[Any]:
        state = self.__state
        operation_context = self._require_execute()
        state._require_run(run_id)
        state._validate_uuid(blob_id, field_name="blob_id")
        row = (
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(blobs_table)
                .join(
                    blob_run_links_table,
                    and_(
                        blob_run_links_table.c.blob_id == blobs_table.c.id,
                        blob_run_links_table.c.run_id == str(run_id),
                        blob_run_links_table.c.direction == "output",
                    ),
                )
                .where(
                    blobs_table.c.id == str(blob_id),
                    blobs_table.c.session_id == state._session_id,
                )
                .with_for_update()
            )
            .one_or_none()
        )
        if row is None:
            raise SessionDerivedCustodyError
        record = self._blob_record(row)
        if record.status != "pending":
            raise BlobStateError(
                str(blob_id),
                message=f"Cannot finalize blob {blob_id} — status is '{record.status}', expected 'pending'",
            )
        if (
            row.custody_operation_id != operation_context.fence.operation_id
            or row.custody_operation_epoch != operation_context.fence.operation_epoch
            or row.custody_operation_kind != operation_context.operation_kind.value
        ):
            raise AuditIntegrityError("run output finalization requires exact EXECUTE custody")
        return row

    def reserve_run_output_storage(
        self,
        *,
        run_id: UUID,
        target_path: str,
        size_bytes: int,
        max_storage_per_session: int,
    ) -> None:
        self._set_run_output_storage(
            run_id=run_id,
            target_path=target_path,
            size_bytes=size_bytes,
            max_storage_per_session=max_storage_per_session,
            admit_growth=True,
        )

    def reconcile_run_output_storage(
        self,
        *,
        run_id: UUID,
        target_path: str,
        size_bytes: int,
        max_storage_per_session: int,
    ) -> None:
        """Account already-existing bytes, including an oversized crash remnant.

        This grants no write capacity. The blob service measures disk under
        the run fence; all subsequent physical growth uses reserve instead.
        """
        self._set_run_output_storage(
            run_id=run_id,
            target_path=target_path,
            size_bytes=size_bytes,
            max_storage_per_session=max_storage_per_session,
            admit_growth=False,
        )

    def _set_run_output_storage(
        self,
        *,
        run_id: UUID,
        target_path: str,
        size_bytes: int,
        max_storage_per_session: int,
        admit_growth: bool,
    ) -> None:
        """Commit physical output capacity before a sink writes another byte.

        A target's reservation includes its retained predecessor and every
        recoverable staging body. Reclaimed capacity is released only after
        filesystem removal has completed. Session custody serializes same-path
        writers; quota authority serializes shared identity/container budgets.
        """
        state = self.__state
        state._require_active()
        context = self._require_execute()
        state._require_run(run_id)
        if type(target_path) is not str or not target_path.strip():
            raise ValueError("target_path must be nonblank")
        if type(size_bytes) is not int or size_bytes < 0:
            raise ValueError("size_bytes must be a non-negative exact integer")
        if type(max_storage_per_session) is not int or max_storage_per_session < 1:
            raise ValueError("max_storage_per_session must be a positive exact integer")
        connection = _resolve_mutation_connection(state._connection_token)
        reservation = connection.execute(
            select(output_storage_reservations_table).where(output_storage_reservations_table.c.target_path == target_path)
        ).one_or_none()
        if reservation is not None and reservation.session_id != state._session_id:
            raise SessionDerivedCustodyError
        reserved_bytes = 0 if reservation is None else reservation.size_bytes
        blob = connection.execute(select(blobs_table).where(blobs_table.c.storage_path == target_path)).one_or_none()
        if blob is not None:
            if blob.session_id != state._session_id:
                raise SessionDerivedCustodyError
            previous_bytes = max(blob.size_bytes, reserved_bytes)
            if blob.status == "pending":
                self._require_pending_run_output(run_id=run_id, blob_id=UUID(blob.id))
                next_bytes = size_bytes
            else:
                # Finalizer cleanup can release reservation overhead, but a
                # sink may never overwrite immutable ready/error blob bytes.
                if size_bytes > previous_bytes:
                    raise AuditIntegrityError("local sink cannot overwrite a finalized blob")
                next_bytes = max(blob.size_bytes, size_bytes)
        else:
            previous_bytes = reserved_bytes
            next_bytes = size_bytes
        additional_bytes = next_bytes - previous_bytes
        current_total = session_storage_bytes_on_connection(connection, session_id=state._session_id)
        if admit_growth and additional_bytes > 0 and current_total + additional_bytes > max_storage_per_session:
            from elspeth.contracts.blobs import BlobQuotaExceededError

            raise BlobQuotaExceededError(state._session_id, current_bytes=current_total, limit_bytes=max_storage_per_session)
        if admit_growth:
            RepositoryQuotaAuthority.admit_storage_bytes(
                state._connection_token,
                session_id=state._session_id,
                additional_bytes=additional_bytes,
                operation="run_output_finalize",
                record=state._quota_exceeded_recorder,
            )
        values = {
            "session_id": state._session_id,
            "run_id": str(run_id),
            "size_bytes": size_bytes,
            "custody_operation_id": context.fence.operation_id,
            "custody_operation_epoch": context.fence.operation_epoch,
        }
        if reservation is None:
            connection.execute(insert(output_storage_reservations_table).values(target_path=target_path, **values))
        else:
            connection.execute(
                update(output_storage_reservations_table)
                .where(output_storage_reservations_table.c.target_path == target_path)
                .values(**values)
            )
        if blob is not None and blob.status == "pending":
            connection.execute(update(blobs_table).where(blobs_table.c.id == blob.id).values(size_bytes=size_bytes))

    def list_run_output_storage_paths(self, *, run_id: UUID) -> tuple[str, ...]:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        return tuple(
            _resolve_mutation_connection(state._connection_token)
            .execute(
                select(output_storage_reservations_table.c.target_path).where(
                    output_storage_reservations_table.c.session_id == state._session_id,
                    output_storage_reservations_table.c.run_id == str(run_id),
                )
            )
            .scalars()
        )

    def mark_run_output_blob_ready(
        self,
        *,
        run_id: UUID,
        blob_id: UUID,
        size_bytes: int,
        content_hash: str,
        max_storage_per_session: int,
    ) -> BlobRecord:
        state = self.__state
        state._require_active()
        operation_context = self._require_execute()
        pending = self._require_pending_run_output(run_id=run_id, blob_id=blob_id)
        if type(size_bytes) is not int or size_bytes < 0:
            raise ValueError("size_bytes must be a non-negative exact integer")
        if (
            type(content_hash) is not str
            or len(content_hash) != 64
            or any(character not in "0123456789abcdef" for character in content_hash)
        ):
            raise ValueError("content_hash must be exactly 64 lowercase hexadecimal characters")
        if type(max_storage_per_session) is not int or max_storage_per_session < 1:
            raise ValueError("max_storage_per_session must be a positive exact integer")
        connection = _resolve_mutation_connection(state._connection_token)
        current_total = session_storage_bytes_on_connection(connection, session_id=state._session_id) - pending.size_bytes
        if type(current_total) is not int:
            raise AuditIntegrityError("Tier 1: blob quota total must be an exact integer")
        if current_total + size_bytes > max_storage_per_session:
            from elspeth.contracts.blobs import BlobQuotaExceededError

            raise BlobQuotaExceededError(
                state._session_id,
                current_bytes=current_total,
                limit_bytes=max_storage_per_session,
            )
        RepositoryQuotaAuthority.admit_storage_bytes(
            state._connection_token,
            session_id=state._session_id,
            additional_bytes=size_bytes - state._require_blob(blob_id).size_bytes,
            operation="run_output_finalize",
            record=state._quota_exceeded_recorder,
        )
        result = connection.execute(
            update(blobs_table)
            .where(
                blobs_table.c.id == str(blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
            )
            .values(
                status="ready",
                size_bytes=size_bytes,
                content_hash=content_hash,
                custody_operation_id=None,
                custody_operation_epoch=None,
                custody_operation_kind=None,
            )
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError
        return self._blob_record(state._require_blob(blob_id))

    def mark_run_output_blob_error(self, *, run_id: UUID, blob_id: UUID) -> BlobRecord:
        state = self.__state
        state._require_active()
        operation_context = self._require_execute()
        self._require_pending_run_output(run_id=run_id, blob_id=blob_id)
        result = _resolve_mutation_connection(state._connection_token).execute(
            update(blobs_table)
            .where(
                blobs_table.c.id == str(blob_id),
                blobs_table.c.session_id == state._session_id,
                blobs_table.c.status == "pending",
                blobs_table.c.custody_operation_id == operation_context.fence.operation_id,
                blobs_table.c.custody_operation_epoch == operation_context.fence.operation_epoch,
                blobs_table.c.custody_operation_kind == operation_context.operation_kind.value,
            )
            .values(
                status="error",
                size_bytes=0,
                content_hash=None,
                custody_operation_id=None,
                custody_operation_epoch=None,
                custody_operation_kind=None,
            )
        )
        if result.rowcount != 1:
            raise SessionDerivedCustodyError
        return self._blob_record(state._require_blob(blob_id))

    def insert_blob_inline_resolutions(
        self,
        *,
        run_id: UUID,
        attempt: int,
        resolutions: Sequence[ResolvedBlobContent],
        resolved_at: datetime,
    ) -> None:
        state = self.__state
        state._require_active()
        self._require_execute()
        state._require_run(run_id)
        if type(attempt) is not int or attempt < 1:
            raise ValueError("attempt must be a positive exact integer")
        resolutions = self._validate_resolutions(resolutions)
        if not isinstance(resolved_at, datetime):
            raise TypeError("resolved_at must be a datetime")
        rows: list[dict[str, Any]] = []
        for resolution in resolutions:
            if type(resolution) is not ResolvedBlobContent:
                raise TypeError("resolutions must contain exact ResolvedBlobContent values")
            blob = state._require_blob(resolution.blob_id)
            if (
                blob.status != "ready"
                or blob.content_hash != resolution.content_hash
                or blob.size_bytes != resolution.byte_length
                or blob.mime_type != resolution.mime_type
            ):
                raise SessionDerivedCustodyError
            rows.append(
                {
                    "run_id": str(run_id),
                    "attempt": attempt,
                    "field_path": resolution.field_path,
                    "blob_id": str(resolution.blob_id),
                    "content_hash": resolution.content_hash,
                    "byte_length": resolution.byte_length,
                    "mime_type": resolution.mime_type,
                    "encoding": resolution.encoding,
                    "resolved_at": resolved_at,
                }
            )
        connection = _resolve_mutation_connection(state._connection_token)
        existing = connection.execute(
            select(blob_inline_resolutions_table).where(
                blob_inline_resolutions_table.c.run_id == str(run_id),
                blob_inline_resolutions_table.c.attempt == attempt,
            )
        ).all()
        if existing:
            recorded_manifest = sorted(
                (row.field_path, row.blob_id, row.content_hash, row.byte_length, row.mime_type, row.encoding) for row in existing
            )
            requested_manifest = sorted(
                (item.field_path, str(item.blob_id), item.content_hash, item.byte_length, item.mime_type, item.encoding)
                for item in resolutions
            )
            if recorded_manifest != requested_manifest:
                raise AuditIntegrityError("Run inline resolution retry does not match its immutable manifest")
            return
        if rows:
            connection.execute(insert(blob_inline_resolutions_table), rows)


@final
class _RepositoryMutationTransaction:
    """Read-only composition of exact capabilities over one transaction."""

    __slots__ = (
        "__blobs",
        "__composer_completion",
        "__composition_states",
        "__interpretations",
        "__runs",
        "__session",
        "__state",
    )

    def __init__(
        self,
        connection: Connection,
        *,
        session_id: str,
        database_now: datetime,
        operation_context: SessionOperationContext | None = None,
        quota_exceeded_recorder: Callable[[QuotaExceeded], None] = refuse_unrecorded_quota_exceeded,
        approval_supersession_recorder: Callable[[ApprovalSupersession], None] = refuse_unrecorded_approval_supersession,
    ) -> None:
        state = _RepositoryMutationState(
            connection,
            session_id=session_id,
            database_now=database_now,
            operation_context=operation_context,
            quota_exceeded_recorder=quota_exceeded_recorder,
            approval_supersession_recorder=approval_supersession_recorder,
        )
        try:
            self.__state = state
            self.__session = _RepositorySessionMutations(state)
            self.__composition_states = _RepositoryCompositionStateMutations(state)
            self.__interpretations = _RepositoryInterpretationMutations(state)
            self.__runs = _RepositoryRunMutations(state)
            self.__blobs = _RepositoryBlobMutations(state)
            self.__composer_completion = _RepositoryComposerCompletionMutations(state)
        except BaseException:
            state._close()
            raise

    @property
    def database_now(self) -> datetime:
        self.__state._require_active()
        return self.__state._database_now

    @property
    def session(self) -> SessionOperationSessionMutations:
        self.__state._require_active()
        return self.__session

    @property
    def composition_states(self) -> SessionOperationCompositionMutations:
        self.__state._require_active()
        return self.__composition_states

    @property
    def interpretations(self) -> SessionOperationInterpretationMutations:
        self.__state._require_active()
        return self.__interpretations

    @property
    def runs(self) -> SessionOperationRunMutations:
        self.__state._require_active()
        return self.__runs

    @property
    def blobs(self) -> SessionOperationBlobMutations:
        self.__state._require_active()
        return self.__blobs

    @property
    def composer_completion(self) -> _RepositoryComposerCompletionMutations:
        self.__state._require_active()
        return self.__composer_completion

    def _close(self) -> None:
        self.__state._close()


@final
class _ForkChildSessionMutations:
    """Exact hidden-child writes over the fork transaction's lifetime token."""

    __slots__ = (
        "__child_context",
        "__child_session_id",
        "__connection_token",
        "__database_now",
        "__parent_session_id",
    )

    def __init__(
        self,
        connection_token: str,
        *,
        parent_session_id: str,
        child_context: SessionOperationContext,
        database_now: datetime,
    ) -> None:
        self.__connection_token = connection_token
        self.__parent_session_id = parent_session_id
        self.__child_context = child_context
        self.__child_session_id = child_context.fence.session_id
        self.__database_now = database_now

    @staticmethod
    def _state_column(value: Any) -> Any:
        return _composition_state_column(value)

    def _require_exact_child_context(self) -> Connection:
        connection = _resolve_fork_mutation_connection(
            self.__connection_token,
            parent_session_id=self.__parent_session_id,
            child_session_id=self.__child_session_id,
        )
        context = self.__child_context
        fence = context.fence
        exact = connection.execute(
            select(session_operation_fences_table.c.session_id).where(
                session_operation_fences_table.c.session_id == self.__child_session_id,
                session_operation_fences_table.c.operation_id == fence.operation_id,
                session_operation_fences_table.c.lease_token == fence.lease_token,
                session_operation_fences_table.c.operation_epoch == fence.operation_epoch,
                session_operation_fences_table.c.operation_kind == context.operation_kind.value,
                session_operation_fences_table.c.released_at.is_(None),
                session_operation_fences_table.c.lease_expires_at > self.__database_now,
            )
        ).one_or_none()
        if exact is None:
            raise AuditIntegrityError("fork child mutation authority is not exact and live")
        return connection

    def insert_child_state(
        self,
        creation: SessionForkChildStateCreation,
    ) -> None:
        _resolve_mutation_connection(self.__connection_token)
        if type(creation) is not SessionForkChildStateCreation:
            raise TypeError("fork child state creation must be exact")
        state = creation.data
        connection = self._require_exact_child_context()
        next_version = connection.execute(
            select(func.coalesce(func.max(composition_states_table.c.version), 0) + 1).where(
                composition_states_table.c.session_id == self.__child_session_id
            )
        ).scalar_one()
        connection = self._require_exact_child_context()
        connection.execute(
            insert(composition_states_table).values(
                id=str(creation.id),
                session_id=self.__child_session_id,
                version=int(next_version),
                source=None,
                sources=self._state_column(state.sources),
                nodes=self._state_column(state.nodes),
                edges=self._state_column(state.edges),
                outputs=self._state_column(state.outputs),
                metadata_=self._state_column(state.metadata_),
                is_valid=state.is_valid,
                validation_errors=serialize_composition_validation_errors(state.validation_errors),
                composer_meta=self._state_column(state.composer_meta),
                derived_from_state_id=None,
                provenance="session_fork",
                created_at=creation.created_at,
            )
        )

        publish_state(connection, self.__child_session_id, str(creation.id))

    def append_child_messages(
        self,
        messages: tuple[SessionForkChildMessageCreation, ...],
    ) -> None:
        _resolve_mutation_connection(self.__connection_token)
        if type(messages) is not tuple:
            raise TypeError("fork child messages must be an exact tuple")
        if any(type(message) is not SessionForkChildMessageCreation for message in messages):
            raise TypeError("fork child messages must contain exact creations")
        connection = self._require_exact_child_context()
        next_sequence = connection.execute(
            select(func.coalesce(func.max(chat_messages_table.c.sequence_no), 0) + 1).where(
                chat_messages_table.c.session_id == self.__child_session_id
            )
        ).scalar_one()
        rows = [
            {
                "id": str(message.id),
                "session_id": self.__child_session_id,
                "role": message.role,
                "content": message.content,
                "raw_content": message.raw_content,
                "tool_calls": normalize_untyped_chat_tool_calls(message.tool_calls, role=message.role),
                "tool_call_id": message.tool_call_id,
                "parent_assistant_id": (str(message.parent_assistant_id) if message.parent_assistant_id is not None else None),
                "writer_principal": message.writer_principal,
                "created_at": message.created_at,
                "composition_state_id": (str(message.composition_state_id) if message.composition_state_id is not None else None),
                "sequence_no": int(next_sequence) + offset,
            }
            for offset, message in enumerate(messages)
        ]
        connection = self._require_exact_child_context()
        if rows:
            # Fork preparation excludes private Composer evidence. Children inherit no effect receipts.
            connection.execute(insert(chat_messages_table), rows)


@final
class _ForkParentReceiptMutations:
    """Exact parent receipt binding over the fork transaction's lifetime token."""

    __slots__ = (
        "__child_session_id",
        "__connection_token",
        "__database_now",
        "__parent_authority",
        "__parent_session_id",
        "__receipt",
    )

    def __init__(
        self,
        connection_token: str,
        *,
        fork_authority: SessionForkAuthority,
        receipt: dict[str, object],
        database_now: datetime,
    ) -> None:
        self.__connection_token = connection_token
        self.__parent_authority = fork_authority.parent
        self.__parent_session_id = fork_authority.parent.parent_context.fence.session_id
        self.__child_session_id = fork_authority.child_context.fence.session_id
        self.__receipt = receipt
        self.__database_now = database_now

    def _require_exact_receipt_authority(self) -> tuple[Connection, OperationReceiptFence, dict[str, object]]:
        connection = _resolve_fork_mutation_connection(
            self.__connection_token,
            parent_session_id=self.__parent_session_id,
            child_session_id=self.__child_session_id,
        )
        fence = self.__parent_authority.receipt_fence
        row = self.__receipt
        if (
            str(fence.session_id) != self.__parent_session_id
            or row["session_id"] != self.__parent_session_id
            or row["kind"] != "session_fork"
            or fence.operation_id != row["operation_id"]
            or fence.lease_token != row["lease_token"]
            or fence.attempt != row["attempt"]
            or row["status"] != "in_progress"
            or _ensure_utc(row["lease_expires_at"]) <= self.__database_now
        ):
            raise AuditIntegrityError("fork parent receipt authority is no longer exact")

        live_row = (
            connection.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == self.__parent_session_id,
                    session_operation_receipts_table.c.operation_id == fence.operation_id,
                )
            )
            .mappings()
            .one_or_none()
        )
        exact_fields = (
            "session_id",
            "operation_id",
            "kind",
            "status",
            "request_hash",
            "lease_token",
            "lease_expires_at",
            "attempt",
            "originating_message_id",
            "result_state_id",
            "result_session_id",
            "response_hash",
            "failure_code",
            "created_at",
            "updated_at",
            "settled_at",
        )
        datetime_fields = {"lease_expires_at", "created_at", "updated_at", "settled_at"}
        if live_row is None or any(
            (
                _ensure_utc(live_row[field]) != _ensure_utc(row[field])
                if field in datetime_fields and live_row[field] is not None and row[field] is not None
                else live_row[field] != row[field]
            )
            for field in exact_fields
        ):
            raise AuditIntegrityError("fork parent live receipt authority differs from cached authority")
        return connection, fence, row

    @staticmethod
    def _null_safe_receipt_predicate(field: str, value: Any) -> ColumnElement[bool]:
        column = session_operation_receipts_table.c[field]
        return column.is_(None) if value is None else column == value

    def bind_fork_receipt(
        self,
        *,
        originating_message_id: UUID,
    ) -> None:
        _resolve_mutation_connection(self.__connection_token)
        if type(originating_message_id) is not UUID:
            raise TypeError("originating_message_id must be an exact UUID")
        message_id = str(originating_message_id)
        connection, fence, row = self._require_exact_receipt_authority()
        current_message_id = row["originating_message_id"]
        current_child_id = row["result_session_id"]
        if current_message_id not in {None, message_id}:
            raise AuditIntegrityError("Fork receipt is bound to a different originating message")
        if current_child_id not in {None, self.__child_session_id}:
            raise AuditIntegrityError("Fork receipt is bound to a different child session")
        exact_fields = (
            "kind",
            "status",
            "request_hash",
            "lease_token",
            "lease_expires_at",
            "attempt",
            "originating_message_id",
            "result_state_id",
            "result_session_id",
            "response_hash",
            "failure_code",
            "created_at",
            "updated_at",
            "settled_at",
        )
        changed = connection.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == self.__parent_session_id,
                session_operation_receipts_table.c.operation_id == fence.operation_id,
                *(self._null_safe_receipt_predicate(field, row[field]) for field in exact_fields),
                session_operation_receipts_table.c.lease_expires_at > self.__database_now,
            )
            .values(
                originating_message_id=message_id,
                result_state_id=row["result_state_id"],
                result_session_id=self.__child_session_id,
                updated_at=self.__database_now,
            )
        ).rowcount
        if changed != 1:
            raise AuditIntegrityError("Fork receipt binding lost its exact authority")
        row.update(
            {
                "originating_message_id": message_id,
                "result_session_id": self.__child_session_id,
                "updated_at": self.__database_now,
            }
        )


@final
class _ForkCreationTransaction:
    """Domain-only parent/hidden-child transaction for fork staging."""

    __slots__ = (
        "__child_created",
        "__child_mutations",
        "__child_session_id",
        "__connection_token",
        "__database_now",
        "__parent_receipt_mutations",
        "__parent_session_id",
        "__receipt",
    )

    def __init__(
        self,
        connection: Connection,
        *,
        fork_authority: SessionForkAuthority,
        receipt: RowMapping,
        database_now: datetime,
        child_created: bool,
    ) -> None:
        if type(fork_authority) is not SessionForkAuthority:
            raise TypeError("fork_authority must be an exact SessionForkAuthority")
        receipt_row = dict(receipt)
        parent_session_id = fork_authority.parent.parent_context.fence.session_id
        child_session_id = fork_authority.child_context.fence.session_id
        self.__connection_token = _register_authorized_fork_mutation_connection(connection, fork_authority)
        try:
            self.__parent_session_id = parent_session_id
            self.__child_session_id = child_session_id
            self.__receipt = receipt_row
            self.__database_now = database_now
            self.__child_created = child_created
            self.__child_mutations = _ForkChildSessionMutations(
                self.__connection_token,
                parent_session_id=parent_session_id,
                child_context=fork_authority.child_context,
                database_now=database_now,
            )
            self.__parent_receipt_mutations = _ForkParentReceiptMutations(
                self.__connection_token,
                fork_authority=fork_authority,
                receipt=receipt_row,
                database_now=database_now,
            )
        except BaseException:
            _unregister_fork_mutation_connection(self.__connection_token)
            raise

    def _require_active(self) -> None:
        _resolve_fork_mutation_connection(
            self.__connection_token,
            parent_session_id=self.__parent_session_id,
            child_session_id=self.__child_session_id,
        )

    @property
    def child_mutations(self) -> SessionForkChildMutations:
        self._require_active()
        return self.__child_mutations

    @property
    def parent_receipt_mutations(self) -> SessionForkParentReceiptMutations:
        self._require_active()
        return self.__parent_receipt_mutations

    @staticmethod
    def _require_uuid(value: UUID, *, field_name: str) -> str:
        if type(value) is not UUID:
            raise TypeError(f"{field_name} must be an exact UUID")
        return str(value)

    def require_parent_fork_receipt(
        self,
        fence: OperationReceiptFence,
    ) -> tuple[Mapping[str, Any], datetime]:
        self._require_active()
        if type(fence) is not OperationReceiptFence:
            raise TypeError("fork receipt fence must be exact")
        row = self.__receipt
        if (
            str(fence.session_id) != self.__parent_session_id
            or fence.operation_id != row["operation_id"]
            or fence.lease_token != row["lease_token"]
            or fence.attempt != row["attempt"]
            or row["status"] != "in_progress"
            or _ensure_utc(row["lease_expires_at"]) <= self.__database_now
        ):
            raise AuditIntegrityError("fork creation receipt authority is no longer exact")
        return dict(row), self.__database_now

    def read_parent_session(self) -> Any | None:
        self._require_active()
        return (
            _resolve_mutation_connection(self.__connection_token)
            .execute(select(sessions_table).where(sessions_table.c.id == self.__parent_session_id))
            .one_or_none()
        )

    def read_parent_message(self, message_id: UUID) -> Any | None:
        self._require_active()
        message_id_str = self._require_uuid(message_id, field_name="message_id")
        return (
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(chat_messages_table).where(
                    chat_messages_table.c.id == message_id_str,
                    chat_messages_table.c.session_id == self.__parent_session_id,
                )
            )
            .one_or_none()
        )

    def read_parent_state(self, state_id: UUID) -> Any | None:
        self._require_active()
        state_id_str = self._require_uuid(state_id, field_name="state_id")
        return (
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(composition_states_table).where(
                    composition_states_table.c.id == state_id_str,
                    composition_states_table.c.session_id == self.__parent_session_id,
                )
            )
            .one_or_none()
        )

    def read_parent_ready_blobs(self) -> tuple[BlobForkPlanEntry, ...]:
        self._require_active()
        rows = (
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(
                    blobs_table.c.id,
                    blobs_table.c.content_hash,
                    blobs_table.c.size_bytes,
                )
                .where(
                    blobs_table.c.session_id == self.__parent_session_id,
                    blobs_table.c.status == "ready",
                )
                .order_by(blobs_table.c.id)
            )
            .all()
        )
        child_id = UUID(self.__child_session_id)
        entries: list[BlobForkPlanEntry] = []
        for row in rows:
            try:
                if type(row.id) is not str:
                    raise TypeError("Expected a stored blob id")
                source_id = UUID(row.id)
                entries.append(
                    BlobForkPlanEntry(
                        source_blob_id=source_id,
                        target_blob_id=fork_blob_id(target_session_id=child_id, source_blob_id=source_id),
                        content_hash=row.content_hash,
                        size_bytes=row.size_bytes,
                    )
                )
            except (TypeError, ValueError) as exc:
                raise AuditIntegrityError("Invalid ready blob in source session fork plan") from exc
        return tuple(entries)

    def read_parent_blob_custody(self) -> tuple[Any, ...]:
        """Read every parent blob's id and storage path, at ANY status.

        Distinct from :meth:`read_parent_ready_blobs`, which is the FORK PLAN's
        reader and is scoped to ``ready``. Custody detection needs the wider
        set: a ``pending`` or ``failed`` parent blob is outside every plan, so
        a reference to it in the source state can never be rebased onto a child
        copy — precisely the custody
        ``sessions/fork_custody.py::_refuse_unrewritable_fork_custody`` refuses
        before the child is staged. Scoping this to ``ready`` would make the
        refusal blind to exactly the rows it exists to catch.
        """
        self._require_active()
        return tuple(
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(blobs_table.c.id, blobs_table.c.storage_path)
                .where(blobs_table.c.session_id == self.__parent_session_id)
                .order_by(blobs_table.c.id)
            )
            .all()
        )

    def read_parent_proposal(self, proposal_id: UUID) -> Any | None:
        self._require_active()
        proposal_id_str = self._require_uuid(proposal_id, field_name="proposal_id")
        return (
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(composition_proposals_table).where(
                    composition_proposals_table.c.session_id == self.__parent_session_id,
                    composition_proposals_table.c.id == proposal_id_str,
                )
            )
            .one_or_none()
        )

    def read_parent_proposal_creation_events(
        self,
        proposal_id: UUID,
    ) -> tuple[Any, ...]:
        self._require_active()
        proposal_id_str = self._require_uuid(proposal_id, field_name="proposal_id")
        return tuple(
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(proposal_events_table).where(
                    proposal_events_table.c.session_id == self.__parent_session_id,
                    proposal_events_table.c.proposal_id == proposal_id_str,
                    proposal_events_table.c.event_type == "proposal.created",
                )
            )
            .all()
        )

    def count_parent_proposal_terminal_events(self, proposal_id: UUID) -> int:
        self._require_active()
        proposal_id_str = self._require_uuid(proposal_id, field_name="proposal_id")
        return int(
            _resolve_mutation_connection(self.__connection_token)
            .execute(
                select(func.count(proposal_events_table.c.id))
                .select_from(proposal_events_table)
                .where(
                    proposal_events_table.c.session_id == self.__parent_session_id,
                    proposal_events_table.c.proposal_id == proposal_id_str,
                    proposal_events_table.c.event_type.in_(("proposal.accepted", "proposal.rejected")),
                )
            )
            .scalar_one()
        )

    def read_child_snapshot(
        self,
    ) -> tuple[Any | None, tuple[ChatMessageRecord, ...], Any | None]:
        from elspeth.web.sessions.transcript_reads import chat_message_from_row

        self._require_active()
        connection = _resolve_mutation_connection(self.__connection_token)
        child = connection.execute(select(sessions_table).where(sessions_table.c.id == self.__child_session_id)).one_or_none()
        messages = tuple(
            chat_message_from_row(row)
            for row in connection.execute(
                select(chat_messages_table)
                .where(chat_messages_table.c.session_id == self.__child_session_id)
                .order_by(chat_messages_table.c.sequence_no)
            ).mappings()
        )
        state = connection.execute(
            select(composition_states_table)
            .where(composition_states_table.c.session_id == self.__child_session_id)
            .where(composition_states_table.c.id == selected_state_id(self.__child_session_id))
            .limit(1)
        ).one_or_none()
        return child, messages, state

    def _close(self) -> None:
        _unregister_fork_mutation_connection(self.__connection_token)

    @property
    def _child_created(self) -> bool:
        return self.__child_created


class _SessionOperationAuthorityRepository:
    """Dialect-specialized implementation shared by PostgreSQL and SQLite."""

    @staticmethod
    def __build_locked_fork_pair_controls() -> tuple[
        Callable[[_SessionOperationAuthorityRepository, str, str], AbstractContextManager[Connection]],
        staticmethod[..., None],
        staticmethod[[], int],
    ]:
        active_pairs: dict[int, tuple[Connection, tuple[str, str]]] = {}
        registry_lock = RLock()

        @contextmanager
        def locked_pair_transaction(
            self: _SessionOperationAuthorityRepository,
            parent_session_id: str,
            child_session_id: str,
        ) -> Iterator[Connection]:
            if parent_session_id == child_session_id:
                raise AuditIntegrityError("fork creation requires distinct parent and hidden-child session ids")
            semantic_pair = (parent_session_id, child_session_id)
            lock_order = tuple(sorted(semantic_pair))
            with ExitStack() as process_stack:
                for session_id in lock_order:
                    process_stack.enter_context(process_session_lock(self._engine, session_id))
                with self._engine.begin() as conn, ExitStack() as transaction_stack:
                    for session_id in lock_order:
                        transaction_stack.enter_context(transaction_session_lock(conn, self._engine, session_id))
                    connection_identity = id(conn)
                    entry = (conn, semantic_pair)
                    with registry_lock:
                        if connection_identity in active_pairs:
                            raise AuditIntegrityError("fork pair connection already has an active lock scope")
                        active_pairs[connection_identity] = entry
                    try:
                        yield conn
                    finally:
                        with registry_lock:
                            try:
                                del active_pairs[connection_identity]
                            except KeyError:
                                raise AuditIntegrityError("fork pair lock scope disappeared before revocation") from None

        def require_active_locked_fork_pair(
            connection: Connection,
            *,
            parent_session_id: str,
            child_session_id: str,
        ) -> None:
            semantic_pair = (parent_session_id, child_session_id)
            with registry_lock:
                active = id(connection) in active_pairs
                entry = active_pairs[id(connection)] if active else None
            if entry is None or entry[0] is not connection or entry[1] != semantic_pair:
                raise AuditIntegrityError("fork transaction construction requires the exact active locked fork pair")

        def active_locked_fork_pair_count() -> int:
            with registry_lock:
                return len(active_pairs)

        return (
            locked_pair_transaction,
            staticmethod(require_active_locked_fork_pair),
            staticmethod(active_locked_fork_pair_count),
        )

    _locked_pair_transaction, _require_active_locked_fork_pair, __active_locked_fork_pair_count = __build_locked_fork_pair_controls()
    del __build_locked_fork_pair_controls

    def __init__(
        self,
        engine: Engine,
        *,
        quota_exceeded_recorder: Callable[[QuotaExceeded], None] = refuse_unrecorded_quota_exceeded,
        approval_supersession_recorder: Callable[[ApprovalSupersession], None] = refuse_unrecorded_approval_supersession,
        lease_upkeep_authority: _SessionOperationAuthorityRepository | None = None,
    ) -> None:
        if lease_upkeep_authority is not None:
            if type(lease_upkeep_authority) is not type(self):
                raise LeaseUpkeepSiblingRefused(LeaseUpkeepSiblingRefusal.WRONG_CLASS)
            if lease_upkeep_authority.lease_upkeep_authority is not None:
                raise LeaseUpkeepSiblingRefused(LeaseUpkeepSiblingRefusal.NESTED)
        self._engine = engine
        self._quota_exceeded_recorder = quota_exceeded_recorder
        self._approval_supersession_recorder = approval_supersession_recorder
        self._lease_upkeep_authority = lease_upkeep_authority

    @property
    def lease_upkeep_authority(self) -> _SessionOperationAuthorityRepository | None:
        """The same authority bound to the dedicated lease-upkeep pool, when wired.

        ``create_app`` always wires it. Only lease renewal and plain release on
        the lease-upkeep workers use it; every other verb stays on this authority.
        """
        return self._lease_upkeep_authority

    def _locked_transaction(self, session_id: str) -> AbstractContextManager[Connection]:
        """The dialect's same-session locked transaction (process + transaction lock).

        Every mutation verb of this repository opens its transaction here. The
        dialect subclasses provide it through ``locked_session_transaction``;
        the base class has no unlocked default, so a session write can never
        run without the session lock.
        """
        raise NotImplementedError(f"{type(self).__name__} must provide a locked same-session transaction")

    def _select_fence(self, conn: Connection, *, session_id: str) -> Row[Any] | None:
        with _lease_row_read(conn.dialect, session_id):
            return _lease_row_as_written(
                conn.execute(
                    select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id)
                ).one_or_none()
            )

    def _expired_owner_allows_takeover(
        self,
        conn: Connection,
        *,
        owner_instance_id: str,
        database_now: datetime,
    ) -> bool:
        del conn, owner_instance_id, database_now
        return False

    def create_session_with_initial_fence(
        self,
        *,
        user_id: str,
        title: str,
        auth_provider_type: AuthProviderType,
        owner_instance_id: str,
        lease_seconds: int,
        shared_import: ImportRecord | None = None,
    ) -> SessionRecord:
        """Create the parent and closed epoch-1 fence in one transaction.

        The identifier and both authority secrets are generated inside this
        lifecycle method.  A primary-key collision rolls back the entire
        attempt and restarts with a fresh session identifier.
        """
        _validate_owner(owner_instance_id)
        _validate_lease_seconds(lease_seconds)

        for _attempt in range(_MAX_SESSION_ID_COLLISION_ATTEMPTS):
            session_id = _new_session_id()
            session_id_text = str(session_id)
            operation_id = _new_operation_id()
            lease_token = _new_lease_token(owner_instance_id=owner_instance_id)
            try:
                with self._locked_transaction(session_id_text) as conn:
                    created_at = sessions_database_now(conn)
                    conn.execute(
                        insert(sessions_table).values(
                            id=session_id_text,
                            user_id=user_id,
                            auth_provider_type=auth_provider_type,
                            title=title,
                            created_at=created_at,
                            updated_at=created_at,
                        )
                    )
                    conn.execute(
                        insert(session_operation_fences_table).values(
                            session_id=session_id_text,
                            operation_id=operation_id,
                            lease_token=lease_token,
                            operation_kind=SessionOperationKind.CREATE.value,
                            owner_instance_id=owner_instance_id,
                            operation_epoch=1,
                            lease_expires_at=created_at + timedelta(seconds=lease_seconds),
                            released_at=None,
                        )
                    )

                    if shared_import is not None:
                        attach_import_on(conn, shared_import, session_id=session_id)
                    release_time = sessions_database_now(conn)
                    released = conn.execute(
                        update(session_operation_fences_table)
                        .where(
                            session_operation_fences_table.c.session_id == session_id_text,
                            session_operation_fences_table.c.operation_id == operation_id,
                            session_operation_fences_table.c.lease_token == lease_token,
                            session_operation_fences_table.c.operation_epoch == 1,
                            session_operation_fences_table.c.operation_kind == SessionOperationKind.CREATE.value,
                            session_operation_fences_table.c.released_at.is_(None),
                        )
                        .values(
                            lease_expires_at=release_time,
                            released_at=release_time,
                        )
                    )
                    if released.rowcount != 1:
                        raise SessionOperationFenceLost(FenceLossReason.MISSING)
                return SessionRecord(
                    id=session_id,
                    user_id=user_id,
                    auth_provider_type=auth_provider_type,
                    title=title,
                    created_at=created_at,
                    updated_at=created_at,
                )
            except IntegrityError:
                if not self._session_exists(session_id_text):
                    raise

        raise RuntimeError("unable to mint a unique server-generated session id")

    def _session_exists(self, session_id: str) -> bool:
        with self._engine.connect() as conn:
            return conn.execute(select(sessions_table.c.id).where(sessions_table.c.id == session_id)).first() is not None

    def acquire(
        self,
        *,
        session_id: UUID,
        operation_kind: SessionOperationKind,
        owner_instance_id: str,
        lease_seconds: int,
    ) -> SessionOperationContext:
        """Advance one retained row and return its immutable authority context.

        ``BLOB_READ`` is the one shareable kind: it is admitted against session
        custody without taking or advancing the row (:meth:`_admit_blob_read`),
        so readers coexist with each other and with one live writer. Every
        other kind is exclusive and advances the row by epoch.
        """
        return self._acquire(
            session_id=session_id,
            operation_kind=operation_kind,
            owner_instance_id=owner_instance_id,
            lease_seconds=lease_seconds,
            identity=None,
        )

    def acquire_identified(
        self,
        *,
        session_id: UUID,
        operation_kind: SessionOperationKind,
        owner_instance_id: str,
        lease_seconds: int,
        identity: OperationIdentity,
    ) -> SessionOperationContext:
        """Acquire for an exclusive operation that may send this statement again.

        The caller makes ``identity`` once and gives it to every try. The row
        is written with it, and a try that finds the row live under exactly
        this identity, owner and kind extends it and returns it, with the
        epoch the row has: an earlier try, whose answer did not arrive, wrote
        it.
        """
        if type(identity) is not OperationIdentity or operation_kind is SessionOperationKind.BLOB_READ:
            raise ValueError("identity must be an OperationIdentity of an exclusive acquisition")
        return self._acquire(
            session_id=session_id,
            operation_kind=operation_kind,
            owner_instance_id=owner_instance_id,
            lease_seconds=lease_seconds,
            identity=identity,
        )

    def _acquire(
        self,
        *,
        session_id: UUID,
        operation_kind: SessionOperationKind,
        owner_instance_id: str,
        lease_seconds: int,
        identity: OperationIdentity | None,
    ) -> SessionOperationContext:
        """The one implementation of :meth:`acquire` and :meth:`acquire_identified`."""
        if type(session_id) is not UUID:
            raise ValueError("session_id must be a UUID")
        _validate_kind(operation_kind)
        _validate_owner(owner_instance_id)
        _validate_lease_seconds(lease_seconds)
        session_id_text = str(session_id)

        if operation_kind is SessionOperationKind.BLOB_READ:
            return self._admit_blob_read(
                session_id=session_id_text,
                owner_instance_id=owner_instance_id,
                lease_seconds=lease_seconds,
            )

        with self._locked_transaction(session_id_text) as conn:
            return self._advance_exclusive_fence_on_connection(
                conn,
                session_id_text=session_id_text,
                operation_kind=operation_kind,
                owner_instance_id=owner_instance_id,
                lease_seconds=lease_seconds,
                identity=identity,
            )

    def release_ended_run_leases(
        self,
        *,
        owner_instance_id: str,
        held: Callable[[], frozenset[OperationIdentity]],
        live_run_ids: frozenset[str],
        row_is_left: Callable[[str, Exception], bool],
        row_stays: Callable[[str], None],
    ) -> int:
        """Release every run's lease of this server that has run out and that nothing in this process holds any more.

        The recovery pass calls this first. Such a row is left by a lease that
        ran out before its release was answered, and by an earlier process
        that had the same instance id. ``held`` names the leases this process
        has an open obligation for, and ``live_run_ids`` the runs whose worker
        still lives here: neither is released. ``held`` is asked after the
        rows have been read: an obligation is opened before its row is
        written, so a lease taken while this step runs is named too.

        The list does not depend on one row. Where a row's operation or token
        cannot be read, only the sessions are listed, and each row is known
        by its own read under its session's lock.

        Each release is of the exact row (operation, token and epoch) of this
        owner and of kind ``EXECUTE``, unreleased and past its deadline in
        database time, under the session's lock. A row that anything has
        taken or released since it was found is left as it is; no other kind
        and no other server's row is touched. Returns how many were released.

        Each row is released by itself. An error at one row's lock, read or
        release is given to ``row_is_left`` with the row's session: where it
        says yes the row stays as it is and the step goes on with the next
        row, otherwise the step ends with that error. ``row_stays`` is told
        the session of each row that is still an unreleased run lease of this
        server and that the step had no cause to release: one that is held,
        whose run lives here, or that has not run out.
        """
        _validate_owner(owner_instance_id)
        if type(live_run_ids) is not frozenset or any(type(run_id) is not str for run_id in live_run_ids):
            raise TypeError("live_run_ids must be a frozenset of exact strings")
        fences = session_operation_fences_table
        ended = (
            fences.c.owner_instance_id == owner_instance_id,
            fences.c.operation_kind == SessionOperationKind.EXECUTE.value,
            fences.c.released_at.is_(None),
        )
        found: list[tuple[str, OperationIdentity | None]]
        try:
            with self._engine.connect() as conn:
                found = [
                    (row.session_id, OperationIdentity(row.operation_id, row.lease_token))
                    for row in conn.execute(select(fences.c.session_id, fences.c.operation_id, fences.c.lease_token).where(*ended)).all()
                ]
        except Exception as error:
            if _stored_value_is_undecodable(error, self._engine.dialect) is None:
                raise
            with self._engine.connect() as conn:
                found = [(session_id, None) for session_id in conn.execute(select(fences.c.session_id).where(*ended)).scalars()]

        def held_now() -> frozenset[OperationIdentity]:
            identities = held()
            if type(identities) is not frozenset or any(type(identity) is not OperationIdentity for identity in identities):
                raise TypeError("held must name a frozenset of OperationIdentity")
            return identities

        held_after_the_list = held_now()
        released = 0
        for session_id, listed in found:
            if listed in held_after_the_list:
                row_stays(session_id)
                continue
            try:
                with self._locked_transaction(session_id) as conn:
                    row = self._select_fence(conn, session_id=session_id)
                    database_now = sessions_database_now(conn)
                    if (
                        row is None
                        or row.released_at is not None
                        or row.owner_instance_id != owner_instance_id
                        or row.operation_kind != SessionOperationKind.EXECUTE.value
                    ):
                        # No run lease of this server any more.
                        continue
                    read = OperationIdentity(row.operation_id, row.lease_token)
                    # A row the list could not name is known by this read, and whether it is held is asked after it.
                    stays = (
                        _ensure_utc(row.lease_expires_at) > database_now
                        or ((read != listed) if listed is not None else (read in held_now()))
                        or (
                            bool(live_run_ids)
                            and conn.execute(
                                select(runs_table.c.id)
                                .where(runs_table.c.session_id == session_id, runs_table.c.id.in_(sorted(live_run_ids)))
                                .limit(1)
                            ).first()
                            is not None
                        )
                    )
                    if not stays:
                        result = conn.execute(
                            update(fences)
                            .where(
                                fences.c.session_id == session_id,
                                fences.c.operation_id == row.operation_id,
                                fences.c.lease_token == row.lease_token,
                                fences.c.operation_epoch == row.operation_epoch,
                                fences.c.operation_kind == SessionOperationKind.EXECUTE.value,
                                fences.c.owner_instance_id == owner_instance_id,
                                fences.c.released_at.is_(None),
                            )
                            .values(released_at=database_now)
                        )
                        if result.rowcount != 1:
                            raise AuditIntegrityError("an ended run lease changed under its session lock")
            except Exception as error:
                # This one row's error. The caller knows an answer of the store from none.
                if not row_is_left(session_id, error):
                    raise
                continue
            if stays:
                row_stays(session_id)
            else:
                # Counted once its transaction has committed.
                released += 1
        return released

    def unreleased_holder(self, session_id: UUID) -> OperationIdentity | None:
        """Read which operation holds this session's lease row unreleased; ``None`` when none does.

        A plain read on a connection of its own: it takes neither the session
        lock nor a row lock, so it does not wait for a writer. It says nothing
        about whether the lease has run out.
        """
        if type(session_id) is not UUID:
            raise ValueError("session_id must be a UUID")
        session_id_text = str(session_id)
        with self._engine.connect() as conn, _lease_row_read(self._engine.dialect, session_id_text):
            row = _lease_row_as_written(
                conn.execute(
                    select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id_text)
                ).one_or_none()
            )
        if row is None or row.released_at is not None:
            return None
        return OperationIdentity(row.operation_id, row.lease_token)

    def _advance_exclusive_fence_on_connection(
        self,
        conn: Connection,
        *,
        session_id_text: str,
        operation_kind: SessionOperationKind,
        owner_instance_id: str,
        lease_seconds: int,
        identity: OperationIdentity | None = None,
        composer_job: bool = False,
    ) -> SessionOperationContext:
        session_row = conn.execute(
            select(sessions_table.c.archived_at).where(sessions_table.c.id == session_id_text).with_for_update()
        ).one_or_none()
        if session_row is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        row = self._select_fence(conn, session_id=session_id_text)
        if row is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        database_now = sessions_database_now(conn)
        released_at = row.released_at
        lease_expires_at = _ensure_utc(row.lease_expires_at)
        if session_row.archived_at is not None:
            if released_at is None and lease_expires_at > database_now:
                raise SessionOperationConflictError(SessionOperationKind(row.operation_kind))
            raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
        if released_at is None:
            if lease_expires_at > database_now:
                if (
                    identity is not None
                    and row.operation_id == identity.operation_id
                    and row.lease_token == identity.lease_token
                    and row.owner_instance_id == owner_instance_id
                    and row.operation_kind == operation_kind.value
                ):
                    # An earlier try of this same acquisition wrote the row.
                    extended = conn.execute(
                        update(session_operation_fences_table)
                        .where(
                            session_operation_fences_table.c.session_id == session_id_text,
                            session_operation_fences_table.c.operation_id == row.operation_id,
                            session_operation_fences_table.c.lease_token == row.lease_token,
                            session_operation_fences_table.c.operation_epoch == row.operation_epoch,
                            session_operation_fences_table.c.released_at.is_(None),
                        )
                        .values(lease_expires_at=database_now + timedelta(seconds=lease_seconds))
                    )
                    if extended.rowcount != 1:
                        raise SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
                    return SessionOperationContext(
                        fence=SessionOperationFence(
                            session_id=session_id_text,
                            operation_id=row.operation_id,
                            lease_token=row.lease_token,
                            operation_epoch=row.operation_epoch,
                        ),
                        operation_kind=operation_kind,
                    )
                if composer_job and row.operation_kind == SessionOperationKind.EXECUTE.value and run_has_ended(conn, row):
                    # Keep the job queued like any other busy writer until release.
                    raise SessionOperationConflictError()
                raise SessionOperationConflictError(SessionOperationKind(row.operation_kind))
            if not self._expired_owner_allows_takeover(
                conn,
                owner_instance_id=row.owner_instance_id,
                database_now=database_now,
            ):
                raise SessionOperationConflictError(
                    session_of_ended_run_lease=session_id_text if row.operation_kind == SessionOperationKind.EXECUTE.value else None
                )

        operation_id = identity.operation_id if identity is not None else _new_operation_id()
        lease_token = identity.lease_token if identity is not None else _new_lease_token(owner_instance_id=owner_instance_id)
        operation_epoch = row.operation_epoch + 1
        result = conn.execute(
            update(session_operation_fences_table)
            .where(
                session_operation_fences_table.c.session_id == session_id_text,
                session_operation_fences_table.c.operation_id == row.operation_id,
                session_operation_fences_table.c.lease_token == row.lease_token,
                session_operation_fences_table.c.operation_epoch == row.operation_epoch,
            )
            .values(
                operation_id=operation_id,
                lease_token=lease_token,
                operation_kind=operation_kind.value,
                owner_instance_id=owner_instance_id,
                operation_epoch=operation_epoch,
                lease_expires_at=database_now + timedelta(seconds=lease_seconds),
                released_at=None,
            )
        )
        if result.rowcount != 1:
            raise SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
        return SessionOperationContext(
            fence=SessionOperationFence(
                session_id=session_id_text,
                operation_id=operation_id,
                lease_token=lease_token,
                operation_epoch=operation_epoch,
            ),
            operation_kind=operation_kind,
        )

    def start_composer_async_operation(
        self,
        claim: ComposerOperationClaim,
        *,
        owner_instance_id: str,
        lease_seconds: int,
        auth_provider_type: str,
    ) -> SessionOperationContext:
        if type(claim) is not ComposerOperationClaim:
            raise TypeError("claim must be ComposerOperationClaim")
        if type(auth_provider_type) is not str or auth_provider_type not in get_args(AuthProviderType):
            raise ValueError("auth_provider_type must name a browser authentication provider")
        _validate_owner(owner_instance_id)
        _validate_lease_seconds(lease_seconds)
        with self._locked_transaction(str(claim.session_id)) as conn:
            job = get_composer_operation_for_start_on_connection(conn, claim)
            if job.claim_owner_instance_id != owner_instance_id:
                raise ComposerOperationFenceLost(session_id=claim.session_id, operation_id=claim.operation_id, attempt=claim.attempt)
            if job.deadline_at <= sessions_database_now(conn):
                body: dict[str, JsonValue] = {
                    "error_type": "composer_operation_deadline_expired",
                    "detail": "The composer request waited too long to start. Please resubmit.",
                    "timeout_seconds": (job.deadline_at - job.created_at).total_seconds(),
                }
                body["request_id"] = job.request_id
                raise ComposerOperationPreconditionRefused(
                    error=ComposerOperationError(
                        http_status=504,
                        failure_code="deadline_expired",
                        error_type="composer_operation_deadline_expired",
                        body=body,
                        diagnostic_id=None,
                    )
                )
            context = self._advance_exclusive_fence_on_connection(
                conn,
                session_id_text=str(claim.session_id),
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=owner_instance_id,
                lease_seconds=lease_seconds,
                composer_job=True,
            )
            user_message_id = check_composer_operation_preconditions_on_connection(conn, job, auth_provider_type=auth_provider_type)
            start_composer_operation_on_connection(conn, claim, context=context, user_message_id=user_message_id)
            return context

    def _admit_blob_read(
        self,
        *,
        session_id: str,
        owner_instance_id: str,
        lease_seconds: int,
    ) -> SessionOperationContext:
        """Admit one shareable read against session custody and record it.

        A read admission holds no fence row, so nothing it does can conflict
        with another reader or with the one live writer, and an exclusive
        acquire (compose, execute, archive) proceeds over open readers. Its
        authority is the session's custody — the session row exists and is not
        archived, the fence row exists — proven under the session lock here
        and re-proven on every renew, compare-and-swap and mutation through
        :meth:`_lock_fence_and_read_database_time`. The minted fence carries a
        fresh operation id and lease token and the row's CURRENT epoch as the
        custody generation it was admitted under; it never matches the row's
        exact-active predicates, so no row-bound arm can mistake it for a
        writer.

        The admission is RECORDED as one ``session_read_admissions`` row
        (epoch 53, elspeth-f98e0ae8b2) keyed by the minted operation id, with
        a database-time expiry ``lease_seconds`` ahead. That row is what every
        later proof compares the context against (:meth:`_prove_read_admission`):
        without it a released or expired read context was indistinguishable
        from a live one. Many rows per session coexist — reads stay shareable.

        Admission also sweeps this session's expired read rows under the
        session lock it already holds. Two admissions sweeping the same rows
        is harmless: each deletes only rows whose expiry has passed at the
        database clock it read, and a row deleted by one sweep is simply
        absent for the other, so no live admission can be lost to the race.
        """
        with self._locked_transaction(session_id) as conn:
            session_row = conn.execute(
                select(sessions_table.c.archived_at).where(sessions_table.c.id == session_id).with_for_update()
            ).one_or_none()
            if session_row is None:
                raise SessionOperationFenceLost(FenceLossReason.MISSING)
            if session_row.archived_at is not None:
                raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
            row = self._select_fence(conn, session_id=session_id)
            if row is None:
                raise SessionOperationFenceLost(FenceLossReason.MISSING)
            custody_epoch = row.operation_epoch
            database_now = sessions_database_now(conn)
            conn.execute(
                delete(session_read_admissions_table).where(
                    session_read_admissions_table.c.session_id == session_id,
                    session_read_admissions_table.c.expires_at <= database_now,
                )
            )
            operation_id = _new_operation_id()
            lease_token = _new_lease_token(owner_instance_id=owner_instance_id)
            conn.execute(
                insert(session_read_admissions_table).values(
                    session_id=session_id,
                    operation_id=operation_id,
                    lease_token=lease_token,
                    owner_instance_id=owner_instance_id,
                    operation_epoch=custody_epoch,
                    admitted_at=database_now,
                    expires_at=database_now + timedelta(seconds=lease_seconds),
                )
            )
        return SessionOperationContext(
            fence=SessionOperationFence(
                session_id=session_id,
                operation_id=operation_id,
                lease_token=lease_token,
                operation_epoch=custody_epoch,
            ),
            operation_kind=SessionOperationKind.BLOB_READ,
        )

    @staticmethod
    def _prove_read_admission(
        conn: Connection,
        context: SessionOperationContext,
        *,
        database_now: datetime,
    ) -> None:
        """Refuse a read context whose admission row is gone, foreign, or expired.

        Runs AFTER the custody proof (session present, not archived, fence
        row present), so a deleted session still reads MISSING. The row is
        selected by ``(session_id, operation_id)``: absent means the admission
        was RELEASED (release deletes its row); a lease token that does not
        match is TOKEN_MISMATCH; an expiry at or before the database clock is
        LEASE_EXPIRED. The recorded ``operation_epoch`` is informational and
        deliberately NOT compared: a writer's epoch advance must not
        invalidate a shareable read (the validate route holds a read while
        its repair pass takes its own COMPOSE inside it).
        """
        fence = context.fence
        row = conn.execute(
            select(session_read_admissions_table.c.lease_token, session_read_admissions_table.c.expires_at).where(
                session_read_admissions_table.c.session_id == fence.session_id,
                session_read_admissions_table.c.operation_id == fence.operation_id,
            )
        ).one_or_none()
        if row is None:
            raise SessionOperationFenceLost(FenceLossReason.RELEASED)
        if row.lease_token != fence.lease_token:
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        if _ensure_utc(row.expires_at) <= database_now:
            raise SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)

    @staticmethod
    def _exact_unreleased_predicates(context: SessionOperationContext) -> tuple[ColumnElement[bool], ...]:
        """This exact fence (identity, epoch and kind), not yet released; no deadline term."""
        fence = context.fence
        return (
            session_operation_fences_table.c.session_id == fence.session_id,
            session_operation_fences_table.c.operation_id == fence.operation_id,
            session_operation_fences_table.c.lease_token == fence.lease_token,
            session_operation_fences_table.c.operation_epoch == fence.operation_epoch,
            session_operation_fences_table.c.operation_kind == context.operation_kind.value,
            session_operation_fences_table.c.released_at.is_(None),
        )

    @staticmethod
    def _exact_active_predicates(
        context: SessionOperationContext,
        database_now: datetime,
    ) -> tuple[ColumnElement[bool], ...]:
        return (
            *_SessionOperationAuthorityRepository._exact_unreleased_predicates(context),
            session_operation_fences_table.c.lease_expires_at > database_now,
        )

    def _raise_fence_lost(
        self,
        conn: Connection,
        context: SessionOperationContext,
        *,
        database_now: datetime,
        execution_release: bool = False,
    ) -> None:
        fence = context.fence
        row = read_lease_row(conn, fence.session_id)
        if row is None:
            reason = FenceLossReason.MISSING
        elif row.operation_epoch != fence.operation_epoch:
            reason = FenceLossReason.STALE_EPOCH
        elif (
            row.operation_id != fence.operation_id
            or row.lease_token != fence.lease_token
            or row.operation_kind != context.operation_kind.value
        ):
            reason = FenceLossReason.TOKEN_MISMATCH
        elif row.released_at is not None:
            reason = FenceLossReason.RELEASED
        elif _ensure_utc(row.lease_expires_at) <= database_now:
            reason = FenceLossReason.LEASE_EXPIRED
        else:
            reason = FenceLossReason.OWNER_INACTIVE
        if execution_release and reason is FenceLossReason.STALE_EPOCH:
            raise CanonicalExecutionReleaseLoss(_EXECUTION_RELEASE_LOSS_ISSUER, context)
        raise SessionOperationFenceLost(reason)

    def _compare_and_swap_on_connection(
        self,
        conn: Connection,
        context: SessionOperationContext,
        *,
        database_now: datetime,
    ) -> None:
        if context.operation_kind is SessionOperationKind.BLOB_READ:
            # A read admission holds no fence row: its authority is the session
            # custody that _lock_fence_and_read_database_time has just proven
            # under this connection (session present, not archived, fence row
            # present) PLUS its own admission row, which must still be live.
            # Nothing is swapped and nothing is written: an ordinary read
            # proof leaves the row untouched.
            self._prove_read_admission(conn, context, database_now=database_now)
            return
        result = conn.execute(
            update(session_operation_fences_table)
            .where(and_(*self._exact_active_predicates(context, database_now)))
            .values(operation_epoch=session_operation_fences_table.c.operation_epoch)
        )
        if result.rowcount != 1:
            self._raise_fence_lost(conn, context, database_now=database_now)

    def _lock_fence_and_read_database_time(
        self,
        conn: Connection,
        context: SessionOperationContext,
    ) -> datetime:
        """Serialize on the fence row before binding its lease decision time."""
        fence = context.fence
        session_row = conn.execute(
            select(sessions_table.c.archived_at).where(sessions_table.c.id == fence.session_id).with_for_update()
        ).one_or_none()
        if session_row is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        if session_row.archived_at is not None:
            raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
        if self._select_fence(conn, session_id=fence.session_id) is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        return sessions_database_now(conn)

    def _lock_fence_for_release_and_read_database_time(
        self,
        conn: Connection,
        context: SessionOperationContext,
    ) -> datetime:
        """Lock an exact releasable fence even after its session is archived.

        Acquisition, renewal, mutation, and ordinary CAS all require an active
        session owner. Release is the terminal exception: any same exact
        current operation must be able to relinquish its fence after a
        separate authorized transaction sets ``archived_at``. Exact active
        predicates still reject stale, replaced, expired, or released owners.
        """
        fence = context.fence
        session_row = conn.execute(
            select(sessions_table.c.archived_at).where(sessions_table.c.id == fence.session_id).with_for_update()
        ).one_or_none()
        if session_row is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        if self._select_fence(conn, session_id=fence.session_id) is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        return sessions_database_now(conn)

    def renew(
        self,
        context: SessionOperationContext,
        *,
        lease_seconds: int,
    ) -> SessionOperationContext:
        _validate_context(context)
        _validate_lease_seconds(lease_seconds)
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            database_now = self._lock_fence_and_read_database_time(conn, context)
            if context.operation_kind is SessionOperationKind.BLOB_READ:
                # Renewal of a read admission: custody proof (just made above),
                # then its own row must be live, then the expiry is extended
                # from the database clock. This is the ONLY per-proof write a
                # read admission ever makes.
                self._prove_read_admission(conn, context, database_now=database_now)
                renewed = conn.execute(
                    update(session_read_admissions_table)
                    .where(
                        session_read_admissions_table.c.session_id == fence.session_id,
                        session_read_admissions_table.c.operation_id == fence.operation_id,
                        session_read_admissions_table.c.lease_token == fence.lease_token,
                        session_read_admissions_table.c.expires_at > database_now,
                    )
                    .values(expires_at=database_now + timedelta(seconds=lease_seconds))
                )
                if renewed.rowcount != 1:
                    raise SessionOperationFenceLost(FenceLossReason.RELEASED)
                return context
            result = conn.execute(
                update(session_operation_fences_table)
                .where(and_(*self._exact_active_predicates(context, database_now)))
                .values(lease_expires_at=database_now + timedelta(seconds=lease_seconds))
            )
            if result.rowcount != 1:
                self._raise_fence_lost(conn, context, database_now=database_now)
        return context

    def compare_and_swap(self, context: SessionOperationContext) -> None:
        self.mutate(context, _composer_liveness_proof)

    def _validate_fork_child_lease_locked(
        self,
        conn: Connection,
        *,
        authority: SessionForkAuthority,
        database_now: datetime,
    ) -> None:
        """Prove the exact composite that permits hidden-child lease upkeep."""
        parent_context = authority.parent.parent_context
        child_context = authority.child_context
        parent_id = parent_context.fence.session_id
        child_id = child_context.fence.session_id
        parent = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == parent_id).with_for_update()).one_or_none()
        if parent is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        if parent.archived_at is not None:
            raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)
        self._compare_and_swap_on_connection(
            conn,
            parent_context,
            database_now=database_now,
        )
        receipt = self._require_fork_receipt_row(
            conn,
            parent_authority=authority.parent,
            database_now=database_now,
        )
        if self._canonical_bound_child_id(receipt["result_session_id"]) != child_id:
            raise AuditIntegrityError("fork child lease is not the receipt's exact bound child")
        child = conn.execute(select(sessions_table).where(sessions_table.c.id == child_id).with_for_update()).mappings().one_or_none()
        if child is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        if child["archived_at"] is None or child["forked_from_session_id"] != parent_id or child["forked_from_message_id"] is None:
            raise AuditIntegrityError("fork child lease requires the exact archived staged child lineage")
        child_fence = self._select_fence(conn, session_id=child_id)
        if child_fence is None:
            raise SessionOperationFenceLost(FenceLossReason.MISSING)
        exact = child_context.fence
        if not (
            child_fence.operation_id == exact.operation_id
            and child_fence.lease_token == exact.lease_token
            and child_fence.operation_epoch == exact.operation_epoch
            and child_fence.operation_kind == SessionOperationKind.SESSION_FORK.value
            and child_fence.released_at is None
            and _ensure_utc(child_fence.lease_expires_at) > database_now
        ):
            self._raise_fence_lost(
                conn,
                child_context,
                database_now=database_now,
            )

    def validate_fork_child_lease(
        self,
        authority: SessionForkAuthority,
    ) -> SessionOperationContext:
        """Validate hidden-child authority without enabling generic archived CAS."""
        if type(authority) is not SessionForkAuthority:
            raise TypeError("authority must be an exact SessionForkAuthority")
        self._validate_fork_parent_authority(authority.parent)
        parent_id = authority.parent.parent_context.fence.session_id
        child_id = authority.child_context.fence.session_id
        with self._locked_pair_transaction(parent_id, child_id) as conn:
            database_now = sessions_database_now(conn)
            self._validate_fork_child_lease_locked(
                conn,
                authority=authority,
                database_now=database_now,
            )
        return authority.child_context

    def renew_fork_child_lease(
        self,
        authority: SessionForkAuthority,
        *,
        lease_seconds: int,
    ) -> SessionOperationContext:
        """Renew only an exact live composite's archived staged child fence."""
        if type(authority) is not SessionForkAuthority:
            raise TypeError("authority must be an exact SessionForkAuthority")
        _validate_lease_seconds(lease_seconds)
        self._validate_fork_parent_authority(authority.parent)
        parent_id = authority.parent.parent_context.fence.session_id
        child_context = authority.child_context
        child_id = child_context.fence.session_id
        with self._locked_pair_transaction(parent_id, child_id) as conn:
            database_now = sessions_database_now(conn)
            self._validate_fork_child_lease_locked(
                conn,
                authority=authority,
                database_now=database_now,
            )
            result = conn.execute(
                update(session_operation_fences_table)
                .where(and_(*self._exact_active_predicates(child_context, database_now)))
                .values(lease_expires_at=database_now + timedelta(seconds=lease_seconds))
            )
            if result.rowcount != 1:
                self._raise_fence_lost(
                    conn,
                    child_context,
                    database_now=database_now,
                )
        return child_context

    def reconcile_blob_reservation(
        self,
        context: SessionOperationContext,
        *,
        expected: BlobRecord,
    ) -> BlobRecord | None:
        """Classify an exact create reservation after an uncertain return."""
        _validate_context(context)
        if type(expected) is not BlobRecord or str(expected.session_id) != context.fence.session_id:
            raise AuditIntegrityError("blob reservation reconciliation has mismatched custody")
        with self._locked_transaction(context.fence.session_id) as conn:
            row = conn.execute(
                select(blobs_table)
                .where(
                    blobs_table.c.id == str(expected.id),
                    blobs_table.c.session_id == context.fence.session_id,
                )
                .with_for_update()
            ).one_or_none()
            if row is None:
                return None
            actual = _RepositoryBlobMutations._blob_record(row)
            mismatch = _RepositoryBlobMutations._blob_stable_identity_mismatch(actual, expected)
            if mismatch is not None:
                raise AuditIntegrityError(f"blob reservation reconciliation found mismatched {mismatch}")
            if actual.status == "pending":
                if (
                    row.custody_operation_id != context.fence.operation_id
                    or row.custody_operation_epoch != context.fence.operation_epoch
                    or row.custody_operation_kind != context.operation_kind.value
                ):
                    raise AuditIntegrityError("blob reservation reconciliation found changed pending custody")
                return actual
            if actual.status == "ready":
                if (
                    row.custody_operation_id is not None
                    or row.custody_operation_epoch is not None
                    or row.custody_operation_kind is not None
                ):
                    raise AuditIntegrityError("ready blob retained transient reservation custody")
                return actual
            raise AuditIntegrityError("blob reservation reconciliation found a changed terminal row")

    def mutate[T](
        self,
        context: SessionOperationContext,
        mutation: Callable[[SessionOperationMutationTransaction], T],
    ) -> T:
        """CAS the exact context and run one bounded mutation atomically.

        The callback never receives the underlying connection.  Its facade is
        closed before this method returns (or re-raises), so it cannot be used
        to perform a write after authority or transaction lifetime ends.
        """
        _validate_context(context)
        if not callable(mutation):
            raise TypeError("mutation must be callable")
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            database_now = self._lock_fence_and_read_database_time(conn, context)
            self._compare_and_swap_on_connection(conn, context, database_now=database_now)
            if mutation is not _composer_liveness_proof:
                require_composer_operation_mutation_on_connection(conn, context)
            transaction = _RepositoryMutationTransaction(
                conn,
                session_id=fence.session_id,
                database_now=database_now,
                operation_context=context,
                quota_exceeded_recorder=self._quota_exceeded_recorder,
                approval_supersession_recorder=self._approval_supersession_recorder,
            )
            try:
                return mutation(transaction)
            finally:
                transaction._close()

    @staticmethod
    def _require_fork_receipt_row(
        conn: Connection,
        *,
        parent_authority: SessionForkParentAuthority,
        database_now: datetime | None = None,
    ) -> RowMapping:
        parent_session_id = parent_authority.parent_context.fence.session_id
        receipt = parent_authority.receipt_fence
        row = (
            conn.execute(
                select(session_operation_receipts_table).where(
                    session_operation_receipts_table.c.session_id == parent_session_id,
                    session_operation_receipts_table.c.operation_id == receipt.operation_id,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise AuditIntegrityError("fork creation receipt is missing")
        if row["kind"] != "session_fork" or row["status"] != "in_progress":
            raise AuditIntegrityError("fork creation receipt is not an in-progress session fork")
        if (
            row["lease_token"] != receipt.lease_token
            or row["attempt"] != receipt.attempt
            or (database_now is not None and _ensure_utc(row["lease_expires_at"]) <= database_now)
        ):
            raise AuditIntegrityError("fork creation receipt fence is not exact and live")
        return row

    @staticmethod
    def _canonical_bound_child_id(value: object) -> str | None:
        if value is None:
            return None
        if type(value) is not str:
            raise AuditIntegrityError("fork creation receipt has a malformed child binding")
        try:
            parsed = UUID(value)
        except ValueError as exc:
            raise AuditIntegrityError("fork creation receipt has a malformed child binding") from exc
        if str(parsed) != value:
            raise AuditIntegrityError("fork creation receipt has a noncanonical child binding")
        return value

    @classmethod
    def _validate_fork_creation_postconditions(
        cls,
        conn: Connection,
        *,
        parent_authority: SessionForkParentAuthority,
        fork_authority: SessionForkAuthority,
        child_session_id: str,
        requested_message_id: UUID,
        previously_bound_child_id: str | None,
        transaction: _ForkCreationTransaction,
        database_now: datetime,
    ) -> None:
        receipt = cls._require_fork_receipt_row(
            conn,
            parent_authority=parent_authority,
            database_now=database_now,
        )
        parent_session_id = parent_authority.parent_context.fence.session_id
        child = conn.execute(select(sessions_table).where(sessions_table.c.id == child_session_id)).mappings().one_or_none()
        fence = (
            conn.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == child_session_id))
            .mappings()
            .one_or_none()
        )
        expected_message_id = str(requested_message_id)
        valid_child = (
            child is not None
            and child["archived_at"] is not None
            and child["forked_from_session_id"] == parent_session_id
            and child["forked_from_message_id"] == expected_message_id
        )
        valid_fence = (
            fence is not None
            and fence["operation_kind"] == SessionOperationKind.SESSION_FORK.value
            and fence["operation_epoch"] >= 2
            and fence["released_at"] is None
            and fence["operation_id"] == fork_authority.child_context.fence.operation_id
            and fence["lease_token"] == fork_authority.child_context.fence.lease_token
            and fence["operation_epoch"] == fork_authority.child_context.fence.operation_epoch
            and _ensure_utc(fence["lease_expires_at"]) > database_now
        )
        valid_transition = (previously_bound_child_id is None and transaction._child_created) or (
            previously_bound_child_id == child_session_id and not transaction._child_created
        )
        if (
            receipt["result_session_id"] != child_session_id
            or receipt["originating_message_id"] != expected_message_id
            or not valid_child
            or not valid_fence
            or not valid_transition
        ):
            raise AuditIntegrityError("fork creation authority postcondition failed")

    @staticmethod
    def _validate_fork_parent_authority(parent_authority: SessionForkParentAuthority) -> None:
        if type(parent_authority) is not SessionForkParentAuthority:
            raise TypeError("parent_authority must be an exact SessionForkParentAuthority")

    @staticmethod
    def _insert_fork_child(
        conn: Connection,
        *,
        parent_authority: SessionForkParentAuthority,
        child_session_id: str,
        child: SessionForkChildCreation,
        owner_instance_id: str,
        lease_expires_at: datetime,
        database_now: datetime,
    ) -> SessionOperationContext:
        parent_session_id = parent_authority.parent_context.fence.session_id
        conn.execute(
            insert(sessions_table).values(
                id=child_session_id,
                user_id=child.user_id,
                auth_provider_type=child.auth_provider_type,
                title=child.title,
                created_at=child.created_at,
                updated_at=child.created_at,
                archived_at=child.archived_at,
                forked_from_session_id=parent_session_id,
                forked_from_message_id=str(child.forked_from_message_id),
            )
        )
        create_operation_id = _new_operation_id()
        create_lease_token = _new_lease_token(owner_instance_id=owner_instance_id)
        conn.execute(
            insert(session_operation_fences_table).values(
                session_id=child_session_id,
                operation_id=create_operation_id,
                lease_token=create_lease_token,
                operation_kind=SessionOperationKind.CREATE.value,
                owner_instance_id=owner_instance_id,
                operation_epoch=1,
                lease_expires_at=database_now,
                released_at=database_now,
            )
        )
        operation_id = _new_operation_id()
        lease_token = _new_lease_token(owner_instance_id=owner_instance_id)
        advanced = conn.execute(
            update(session_operation_fences_table)
            .where(
                session_operation_fences_table.c.session_id == child_session_id,
                session_operation_fences_table.c.operation_id == create_operation_id,
                session_operation_fences_table.c.lease_token == create_lease_token,
                session_operation_fences_table.c.operation_epoch == 1,
                session_operation_fences_table.c.operation_kind == SessionOperationKind.CREATE.value,
                session_operation_fences_table.c.released_at.is_not(None),
            )
            .values(
                operation_id=operation_id,
                lease_token=lease_token,
                operation_kind=SessionOperationKind.SESSION_FORK.value,
                operation_epoch=2,
                lease_expires_at=lease_expires_at,
                released_at=None,
            )
        )
        if advanced.rowcount != 1:
            raise AuditIntegrityError("fork child CREATE-to-SESSION_FORK transition failed")
        return SessionOperationContext(
            fence=SessionOperationFence(
                session_id=child_session_id,
                operation_id=operation_id,
                lease_token=lease_token,
                operation_epoch=2,
            ),
            operation_kind=SessionOperationKind.SESSION_FORK,
        )

    @staticmethod
    def _resume_or_take_over_fork_child(
        conn: Connection,
        *,
        child_session_id: str,
        owner_instance_id: str,
        lease_expires_at: datetime,
        database_now: datetime,
    ) -> SessionOperationContext:
        row = read_lease_row(conn, child_session_id)
        if row is None or row.operation_kind != SessionOperationKind.SESSION_FORK.value or row.operation_epoch < 2:
            raise AuditIntegrityError("bound fork child has no SESSION_FORK authority")
        row_expiry = _ensure_utc(row.lease_expires_at)
        if row.released_at is None and row_expiry > database_now:
            if row.owner_instance_id != owner_instance_id or row_expiry != _ensure_utc(lease_expires_at):
                raise AuditIntegrityError("bound fork child has an independently live session authority")
            return SessionOperationContext(
                fence=SessionOperationFence(
                    session_id=child_session_id,
                    operation_id=row.operation_id,
                    lease_token=row.lease_token,
                    operation_epoch=row.operation_epoch,
                ),
                operation_kind=SessionOperationKind.SESSION_FORK,
            )
        operation_id = _new_operation_id()
        lease_token = _new_lease_token(owner_instance_id=owner_instance_id)
        epoch = row.operation_epoch + 1
        advanced = conn.execute(
            update(session_operation_fences_table)
            .where(
                session_operation_fences_table.c.session_id == child_session_id,
                session_operation_fences_table.c.operation_id == row.operation_id,
                session_operation_fences_table.c.lease_token == row.lease_token,
                session_operation_fences_table.c.operation_epoch == row.operation_epoch,
            )
            .values(
                operation_id=operation_id,
                lease_token=lease_token,
                operation_kind=SessionOperationKind.SESSION_FORK.value,
                owner_instance_id=owner_instance_id,
                operation_epoch=epoch,
                lease_expires_at=lease_expires_at,
                released_at=None,
            )
        )
        if advanced.rowcount != 1:
            raise AuditIntegrityError("fork child takeover compare-and-swap failed")
        return SessionOperationContext(
            fence=SessionOperationFence(
                session_id=child_session_id,
                operation_id=operation_id,
                lease_token=lease_token,
                operation_epoch=epoch,
            ),
            operation_kind=SessionOperationKind.SESSION_FORK,
        )

    def mutate_fork_creation[T](
        self,
        parent_authority: SessionForkParentAuthority,
        child: SessionForkChildCreation,
        mutation: Callable[[SessionForkCreationTransaction, SessionForkAuthority], T],
    ) -> T:
        """Run receipt-backed fork staging under canonical parent/hidden-child locks."""
        self._validate_fork_parent_authority(parent_authority)
        if type(child) is not SessionForkChildCreation:
            raise TypeError("child must be an exact SessionForkChildCreation")
        if not callable(mutation):
            raise TypeError("mutation must be callable")

        parent_context = parent_authority.parent_context
        parent_id = parent_context.fence.session_id
        candidate_id = str(_new_session_id())
        for _attempt in range(_MAX_SESSION_ID_COLLISION_ATTEMPTS):
            with self._engine.connect() as probe:
                probe_row = self._require_fork_receipt_row(
                    probe,
                    parent_authority=parent_authority,
                )
                bound_child_id = self._canonical_bound_child_id(probe_row["result_session_id"])
            locked_child_id = bound_child_id or candidate_id
            retry_child_id: str | None = None
            with self._locked_pair_transaction(parent_id, locked_child_id) as conn:
                current_row = self._require_fork_receipt_row(
                    conn,
                    parent_authority=parent_authority,
                )
                current_bound_child_id = self._canonical_bound_child_id(current_row["result_session_id"])
                if current_bound_child_id is not None and current_bound_child_id != locked_child_id:
                    retry_child_id = current_bound_child_id
                else:
                    database_now = self._lock_fence_and_read_database_time(conn, parent_context)
                    self._compare_and_swap_on_connection(
                        conn,
                        parent_context,
                        database_now=database_now,
                    )
                    current_row = self._require_fork_receipt_row(
                        conn,
                        parent_authority=parent_authority,
                        database_now=database_now,
                    )
                    parent_row = conn.execute(
                        select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == parent_id)
                    ).one()
                    if current_bound_child_id is None:
                        child_context = self._insert_fork_child(
                            conn,
                            parent_authority=parent_authority,
                            child_session_id=locked_child_id,
                            child=child,
                            owner_instance_id=parent_row.owner_instance_id,
                            lease_expires_at=parent_row.lease_expires_at,
                            database_now=database_now,
                        )
                        child_created = True
                    else:
                        child_context = self._resume_or_take_over_fork_child(
                            conn,
                            child_session_id=locked_child_id,
                            owner_instance_id=parent_row.owner_instance_id,
                            lease_expires_at=parent_row.lease_expires_at,
                            database_now=database_now,
                        )
                        child_created = False
                    fork_authority = SessionForkAuthority(
                        parent=parent_authority,
                        child_context=child_context,
                    )
                    transaction = _ForkCreationTransaction(
                        conn,
                        fork_authority=fork_authority,
                        receipt=current_row,
                        database_now=database_now,
                        child_created=child_created,
                    )
                    try:
                        result = mutation(transaction, fork_authority)
                        self._validate_fork_creation_postconditions(
                            conn,
                            parent_authority=parent_authority,
                            fork_authority=fork_authority,
                            child_session_id=locked_child_id,
                            requested_message_id=child.forked_from_message_id,
                            previously_bound_child_id=current_bound_child_id,
                            transaction=transaction,
                            database_now=database_now,
                        )
                        return result
                    finally:
                        transaction._close()
            if retry_child_id is not None:
                candidate_id = retry_child_id
                continue
        raise RuntimeError("fork creation child binding did not stabilize under canonical pair locks")

    def release(self, context: SessionOperationContext) -> None:
        _validate_context(context)
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            database_now = self._lock_fence_for_release_and_read_database_time(conn, context)
            if context.operation_kind is SessionOperationKind.BLOB_READ:
                # A read admission releases by DELETING its own row after the
                # terminal-tolerant custody proof above (archived session still
                # releasable, missing session still refused — the writers'
                # contract) and its own liveness proof: a released, foreign or
                # expired read context cannot release twice.
                self._prove_read_admission(conn, context, database_now=database_now)
                released = conn.execute(
                    delete(session_read_admissions_table).where(
                        session_read_admissions_table.c.session_id == fence.session_id,
                        session_read_admissions_table.c.operation_id == fence.operation_id,
                        session_read_admissions_table.c.lease_token == fence.lease_token,
                    )
                )
                if released.rowcount != 1:
                    raise SessionOperationFenceLost(FenceLossReason.RELEASED)
                return
            result = conn.execute(
                update(session_operation_fences_table)
                .where(and_(*self._exact_active_predicates(context, database_now)))
                .values(lease_expires_at=database_now, released_at=database_now)
            )
            if result.rowcount != 1:
                self._raise_fence_lost(
                    conn,
                    context,
                    database_now=database_now,
                    execution_release=context.operation_kind is SessionOperationKind.EXECUTE,
                )

    def release_at_close(self, context: SessionOperationContext) -> CloseReleaseOutcome:
        """Release this lease's own exact fence at close, whether or not its deadline has passed.

        The lease calls this only after its work and renewal have stopped. The
        compare-and-swap names the exact operation, token, epoch and kind and
        requires the row to be unreleased, so a fence that another operation
        has since taken over is never released here; that case raises the same
        loss as ``release``. The deadline is never moved later. A read
        admission (``BLOB_READ``) holds no fence row and keeps the ordinary
        release.
        """
        _validate_context(context)
        if context.operation_kind is SessionOperationKind.BLOB_READ:
            self.release(context)
            return CloseReleaseOutcome.RELEASED_LIVE
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            database_now = self._lock_fence_for_release_and_read_database_time(conn, context)
            row = self._select_fence(conn, session_id=fence.session_id)
            expiry = session_operation_fences_table.c.lease_expires_at
            result = conn.execute(
                update(session_operation_fences_table)
                .where(and_(*self._exact_unreleased_predicates(context)))
                .values(
                    lease_expires_at=case((expiry > database_now, database_now), else_=expiry),
                    released_at=database_now,
                )
            )
            if result.rowcount != 1:
                self._raise_fence_lost(
                    conn,
                    context,
                    database_now=database_now,
                    execution_release=context.operation_kind is SessionOperationKind.EXECUTE,
                )
            if row is None:
                raise AuditIntegrityError("close release updated a fence its own transaction did not read")
            if _ensure_utc(row.lease_expires_at) <= database_now:
                return CloseReleaseOutcome.RELEASED_AFTER_EXPIRY
            return CloseReleaseOutcome.RELEASED_LIVE

    def archive_delete(self, context: SessionOperationContext) -> None:
        """Delete a parent only while its exact current archive fence is live."""
        _validate_context(context)
        if context.operation_kind is not SessionOperationKind.ARCHIVE:
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            database_now = self._lock_fence_and_read_database_time(conn, context)
            self._compare_and_swap_on_connection(
                conn,
                context,
                database_now=database_now,
            )
            result = conn.execute(delete(sessions_table).where(sessions_table.c.id == fence.session_id))
            if result.rowcount != 1:
                raise SessionOperationFenceLost(FenceLossReason.MISSING)

    def reconcile_archive_delete(self, context: SessionOperationContext) -> ArchiveDeleteReconciliation:
        """Prove whether an exact archive context is current or was consumed.

        This read-only probe deliberately performs no repair. A half-present
        parent/fence pair is an audit invariant breach, not a recoverable
        archive outcome.
        """
        _validate_context(context)
        if context.operation_kind is not SessionOperationKind.ARCHIVE:
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        fence = context.fence
        with self._locked_transaction(fence.session_id) as conn:
            session_row = conn.execute(select(sessions_table.c.id).where(sessions_table.c.id == fence.session_id)).one_or_none()
            fence_row = self._select_fence(conn, session_id=fence.session_id)
            if session_row is None and fence_row is None:
                return ArchiveDeleteReconciliation.CONSUMED
            if (session_row is None) != (fence_row is None):
                raise AuditIntegrityError("session operation archive reconciliation found a half-present session/fence pair")
            database_now = sessions_database_now(conn)
            exact = conn.execute(
                select(session_operation_fences_table.c.session_id).where(and_(*self._exact_active_predicates(context, database_now)))
            ).one_or_none()
            if exact is None:
                self._raise_fence_lost(conn, context, database_now=database_now)
            return ArchiveDeleteReconciliation.CURRENT

    def archive_cleanup_is_consumed(self, session_id: UUID) -> bool:
        """Read terminal truth while the caller retains blob custody.

        A filesystem obligation cannot grant a lease. Only absence of both
        the parent and its fence permits consumed-resource cleanup; an extant
        session is left to its current owner and ordinary lease recovery.
        """
        if type(session_id) is not UUID:
            raise TypeError("session_id must be UUID")
        sid = str(session_id)
        with self._locked_transaction(sid) as conn:
            session_row = conn.execute(select(sessions_table.c.id).where(sessions_table.c.id == sid)).one_or_none()
            fence_row = self._select_fence(conn, session_id=sid)
            if (session_row is None) != (fence_row is None):
                raise AuditIntegrityError("archive cleanup found a half-present session/fence pair")
            return session_row is None

    def classify_archive_manifest(
        self,
        current_context: SessionOperationContext,
        *,
        manifest_operation_id: UUID | str,
        manifest_operation_epoch: int,
    ) -> ArchiveManifestRelation:
        """Classify one detached manifest against exact current archive authority.

        This read-only operation neither repairs filesystem state nor mutates
        session authority. The caller retains responsibility for choosing and
        executing the corresponding restore, purge, or retirement action.
        """
        _validate_context(current_context)
        if current_context.operation_kind is not SessionOperationKind.ARCHIVE:
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        manifest_id, manifest_epoch = _validate_archive_manifest_identity(
            manifest_operation_id,
            manifest_operation_epoch,
        )
        fence = current_context.fence
        try:
            parsed_session_id = UUID(fence.session_id)
        except ValueError as exc:
            raise ValueError("current_context session id must be a canonical UUID") from exc
        if str(parsed_session_id) != fence.session_id:
            raise ValueError("current_context session id must be a canonical UUID")

        with self._locked_transaction(fence.session_id) as conn:
            fence_row = self._select_fence(conn, session_id=fence.session_id)
            session_row = conn.execute(select(sessions_table.c.id).where(sessions_table.c.id == fence.session_id)).one_or_none()
            if (session_row is None) != (fence_row is None):
                raise AuditIntegrityError("session operation archive manifest classification found a half-present session/fence pair")
            if session_row is None:
                raise SessionOperationFenceLost(FenceLossReason.MISSING)

            database_now = sessions_database_now(conn)
            exact = conn.execute(
                select(session_operation_fences_table.c.session_id).where(
                    and_(*self._exact_active_predicates(current_context, database_now))
                )
            ).one_or_none()
            if exact is None:
                self._raise_fence_lost(
                    conn,
                    current_context,
                    database_now=database_now,
                )

            current_epoch = fence.operation_epoch
            if manifest_epoch > current_epoch:
                raise AuditIntegrityError("archive manifest records a future operation epoch")
            if manifest_epoch == current_epoch:
                if manifest_id != fence.operation_id:
                    raise AuditIntegrityError("archive manifest records the same operation epoch with a different operation id")
                return ArchiveManifestRelation.CURRENT_OPERATION
            return ArchiveManifestRelation.STALE_OPERATION


class PostgresSessionOperationRepository(_SessionOperationAuthorityRepository):
    """Distributed authority using PostgreSQL row locks and database time."""

    def __init__(
        self,
        engine: Engine,
        *,
        quota_exceeded_recorder: Callable[[QuotaExceeded], None] = refuse_unrecorded_quota_exceeded,
        approval_supersession_recorder: Callable[[ApprovalSupersession], None] = refuse_unrecorded_approval_supersession,
        lease_upkeep_authority: PostgresSessionOperationRepository | None = None,
    ) -> None:
        if engine.dialect.name != "postgresql":
            raise ValueError("PostgresSessionOperationRepository requires PostgreSQL")
        super().__init__(
            engine,
            quota_exceeded_recorder=quota_exceeded_recorder,
            approval_supersession_recorder=approval_supersession_recorder,
            lease_upkeep_authority=lease_upkeep_authority,
        )

    @contextmanager
    def _locked_transaction(self, session_id: str) -> Iterator[Connection]:
        with locked_session_transaction(self._engine, session_id) as conn:
            yield conn

    def _select_fence(self, conn: Connection, *, session_id: str) -> Row[Any] | None:
        with _lease_row_read(conn.dialect, session_id):
            return _lease_row_as_written(
                conn.execute(
                    select(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == session_id)
                    .with_for_update()
                ).one_or_none()
            )

    def _expired_owner_allows_takeover(
        self,
        conn: Connection,
        *,
        owner_instance_id: str,
        database_now: datetime,
    ) -> bool:
        owner = conn.execute(
            select(web_instances_table.c.lease_expires_at).where(web_instances_table.c.instance_id == owner_instance_id).with_for_update()
        ).one_or_none()
        return owner is not None and _ensure_utc(owner.lease_expires_at) <= database_now


@final
class _RepositoryComposerCompletionMutations:
    """Completion-audit capability bound to one private BLOB_READ transaction."""

    __slots__ = ("__state",)

    def __init__(self, state: _RepositoryMutationState) -> None:
        self.__state = state

    def _require_state(
        self,
        composition_state_id: UUID,
        *,
        require_latest: bool,
    ) -> None:
        state = self.__state
        state._require_active()
        context = state._operation_context
        # A completion event is a write on the composition, so it takes
        # writer authority. The shareable BLOB_READ admission holds no fence
        # row and can never carry one (elspeth-bf52d495a2, option A).
        if context is None or context.operation_kind is not SessionOperationKind.COMPOSE:
            raise AuditIntegrityError("composer completion mutation is not authorized for this operation kind")
        state._validate_uuid(composition_state_id, field_name="composition_state_id")
        connection = _resolve_mutation_connection(state._connection_token)
        owned = connection.execute(
            select(composition_states_table.c.id).where(
                composition_states_table.c.id == str(composition_state_id),
                composition_states_table.c.session_id == state._session_id,
            )
        ).one_or_none()
        if owned is None:
            raise SessionDerivedCustodyError
        if require_latest:
            latest_id = connection.execute(
                select(composition_states_table.c.id)
                .where(composition_states_table.c.session_id == state._session_id)
                .where(composition_states_table.c.id == selected_state_id(state._session_id))
                .limit(1)
            ).scalar_one_or_none()
            if latest_id != str(composition_state_id):
                raise SessionDerivedCustodyError

    @staticmethod
    def _require_actor(actor: str) -> None:
        if type(actor) is not str or not actor.strip():
            raise ValueError("actor must be a nonblank exact string")

    @staticmethod
    def _require_timestamp(value: datetime, *, field_name: str) -> datetime:
        if type(value) is not datetime:
            raise TypeError(f"{field_name} must be an exact datetime")
        if value.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware")
        return value.astimezone(UTC)

    def mark_ready_for_review(
        self,
        *,
        composition_state_id: UUID,
        actor: str,
        created_at: datetime,
        payload_digest: str,
        expires_at: datetime,
    ) -> UUID:
        self._require_state(composition_state_id, require_latest=True)
        self._require_actor(actor)
        created_at = self._require_timestamp(created_at, field_name="created_at")
        expires_at = self._require_timestamp(expires_at, field_name="expires_at")
        if type(payload_digest) is not str or not payload_digest.strip():
            raise ValueError("payload_digest must be a nonblank exact string")
        state = self.__state
        event_id = uuid4()
        _resolve_mutation_connection(state._connection_token).execute(
            insert(composer_completion_events_table).values(
                id=str(event_id),
                session_id=state._session_id,
                composition_state_id=str(composition_state_id),
                event_type="mark_ready_for_review",
                actor=actor,
                created_at=created_at,
                payload_digest=payload_digest,
                expires_at=expires_at,
            )
        )
        return event_id

    def record_yaml_export(
        self,
        *,
        composition_state_id: UUID,
        actor: str,
        created_at: datetime,
    ) -> None:
        self._require_state(composition_state_id, require_latest=False)
        self._require_actor(actor)
        created_at = self._require_timestamp(created_at, field_name="created_at")
        state = self.__state
        _resolve_mutation_connection(state._connection_token).execute(
            insert(composer_completion_events_table).values(
                id=str(uuid4()),
                session_id=state._session_id,
                composition_state_id=str(composition_state_id),
                event_type="export_yaml",
                actor=actor,
                created_at=created_at,
                payload_digest=None,
                expires_at=None,
            )
        )


def _composer_liveness_proof(_transaction: SessionOperationMutationTransaction) -> None:
    """Prove lease liveness without authorizing a business mutation."""
