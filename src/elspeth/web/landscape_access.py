"""Fail-closed web-layer access to writable Landscape databases, and the judging of a read that failed."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.checkpoint.manager import CheckpointCorruptionError
from elspeth.core.ids import generate_id
from elspeth.core.landscape.database import LandscapeDB, sqlite_storage_is_away
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.landscape.unanswered import driver_refused_write
from elspeth.core.payload_ledger.arbitration import transient_reason
from elspeth.web.deployment_contract import resolve_deployment_state_mode
from elspeth.web.schema_probe import postgres_engine_kwargs
from elspeth.web.sessions.protocol import DamagedRunRecordError

if TYPE_CHECKING:
    from elspeth.contracts.audit import SecretResolutionOccurrenceKind
    from elspeth.core.security.secret_audit import SecretAccessRecorder
    from elspeth.web.config import WebSettings


def landscape_create_tables_allowed(
    settings: WebSettings,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
) -> bool:
    """Return whether this deployment may lazily create Landscape schema."""
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    return state_mode == "sqlite-single"


def open_landscape_db(
    settings: WebSettings,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
) -> LandscapeDB:
    """Open a writable Landscape database with the deployment schema policy."""
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    create_tables = state_mode == "sqlite-single"
    if state_mode == "external-postgresql":
        url = settings.landscape_url
        assert url is not None
    else:
        url = settings.get_landscape_url()
    return LandscapeDB.from_url(
        url,
        passphrase=settings.landscape_passphrase,
        create_tables=create_tables,
        **postgres_engine_kwargs(url),
    )


@contextmanager
def web_secret_access_recorder(
    db: LandscapeDB | None,
    occurrence_kind: SecretResolutionOccurrenceKind,
    *,
    run_id: str | None = None,
) -> Iterator[SecretAccessRecorder]:
    """Create one occurrence recorder on the process-owned Landscape handle."""
    from elspeth.contracts.audit import SecretAuditActivity
    from elspeth.core.security.secret_audit import SecretAccessRecorder

    if db is None:
        raise RuntimeError("Web secret access requires the process Landscape handle")
    yield SecretAccessRecorder(
        SecretUseRepository(db),
        SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind=occurrence_kind, run_id=run_id),
    )


@contextmanager
def record_of_run(run_id: str) -> Iterator[None]:
    """Name an integrity failure met here as damage to this one run's record.

    Only for reads of the run's own rows, on a store that is already open and
    was found sound: opening the store, building its readers and reading its
    clock stay outside, because their failures belong to every run. A run's
    values are parsed as well as checked, so damage also arrives as a
    ``ValueError``. The recorder reports a store that did not answer as a
    ``LandscapeRecordError`` raised from the database's own error; that is the
    store, not the run, and it passes through.
    """
    try:
        yield
    except (AuditIntegrityError, CheckpointCorruptionError, ValueError) as failure:
        if isinstance(failure, LandscapeRecordError) and isinstance(failure.__cause__, SQLAlchemyError):
            raise
        raise DamagedRunRecordError(run_id, error_type=type(failure).__name__) from failure


def read_audit_run_status(settings: WebSettings, run_id: str) -> RunStatus | None:
    """The run's status in the audit record, read on a connection of its own; None when it has no record there.

    Damage to the run's own row is a ``DamagedRunRecordError``.
    """
    with open_landscape_db(settings) as db:
        run_lifecycle = RecorderFactory(db).run_lifecycle
        with record_of_run(run_id):
            run = run_lifecycle.get_run(run_id)
    return None if run is None else run.status


def store_refuses_writes(failure: BaseException, engine: Engine) -> bool:
    """A storage refusal, directly or behind the recorder's own wrapper."""
    cause = failure.__cause__ if type(failure) is LandscapeRecordError else failure
    return isinstance(cause, DBAPIError) and driver_refused_write(cause, engine)


def audit_store_did_not_answer(failure: BaseException, engine: Engine) -> bool:
    """Whether ``failure`` is the audit store giving no answer, as opposed to an answer that refuses.

    No answer is a held lock, a connection that was lost, a connect that
    ended before a server judged a credential, a connection pool that had none
    free in time, or a SQLite file that could not be opened or read: a later
    read may succeed. A damaged store, a refused
    credential and a schema that does not fit are answers, and stay the errors
    they are. The worker that leaves a run and the recovery pass that defers
    it both ask here, so a run is never left that every pass then fails on.
    Each read of the recovery pass opens a pool of its own, so its callers do
    not need to catch a pool timeout.

    ``engine`` is an engine of the audit store: it names the driver whose
    errors are judged. The failure is judged as raised, or one hop down when a
    repository wrapped it in ``LandscapeRecordError``; no longer chain is
    walked. The statement-limit reason is not accepted: these reads set no
    limit of their own, so that reason could only come from a limit an earlier
    transaction of the same thread left behind.
    """
    cause = failure.__cause__ if isinstance(failure, LandscapeRecordError) else failure
    if isinstance(cause, PoolTimeoutError):
        # The engine leaves a run for it too: see ``store_unanswered_reason``.
        return True
    if not isinstance(cause, DBAPIError):
        return False
    if sqlite_storage_is_away(cause, engine):
        return True
    reason = transient_reason(cause, engine)
    return reason is not None and reason != "statement_timeout"
