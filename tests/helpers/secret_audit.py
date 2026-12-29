"""Real in-memory secret-access recorder for tests outside a Landscape fixture."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.engine import Engine

from elspeth.contracts.audit import SecretAuditActivity, SecretResolutionOccurrenceKind
from elspeth.core.ids import generate_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
from elspeth.web.secrets.user_store import UserSecretStore


@contextmanager
def recorded_secret_accesses(
    kind: SecretResolutionOccurrenceKind = "web_validate",
    *,
    run_id: str | None = None,
) -> Iterator[SecretAccessRecorder]:
    db = LandscapeDB.from_url("sqlite:///:memory:")
    try:
        yield SecretAccessRecorder(
            SecretUseRepository(db),
            SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind=kind, run_id=run_id),
        )
    finally:
        db.close()


@contextmanager
def recorded_web_secret_accesses(
    _db: object,
    kind: SecretResolutionOccurrenceKind,
    *,
    run_id: str | None = None,
) -> Iterator[SecretAccessRecorder]:
    """Match the production Web recorder factory while retaining a real repository."""
    with recorded_secret_accesses(kind, run_id=run_id) as recorder:
        yield recorder


@contextmanager
def recorded_scoped_secret_accesses(
    kind: SecretResolutionOccurrenceKind,
    run_id: str | None,
) -> Iterator[SecretAccessRecorder]:
    """Match ``ScopedSecretResolver``'s required occurrence factory."""
    with recorded_secret_accesses(kind, run_id=run_id) as recorder:
        yield recorder


def scoped_secret_service_without_secrets(session_engine: Engine) -> ScopedSecretResolver:
    """The production resolver over a real, empty user store and no allowed server secrets."""
    user_store = UserSecretStore(engine=session_engine, master_key="secret-service-of-a-test-master-key")
    service = WebSecretService(user_store=user_store, server_store=ServerSecretStore(()))
    return ScopedSecretResolver(service, "local", secret_recorder_factory=recorded_scoped_secret_accesses)
