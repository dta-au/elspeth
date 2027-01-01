"""Real in-memory secret-access recorder for tests outside a Landscape fixture."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import Mock

from sqlalchemy.engine import Engine

from elspeth.contracts.audit import SecretAuditActivity, SecretResolutionOccurrenceKind
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem
from elspeth.core.ids import generate_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
from elspeth.web.secrets.user_store import UserSecretStore
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings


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
    occurrence_kind: SecretResolutionOccurrenceKind,
    run_id: str | None = None,
) -> Iterator[SecretAccessRecorder]:
    """Match ``ScopedSecretResolver``'s required occurrence factory."""
    with recorded_secret_accesses(occurrence_kind, run_id=run_id) as recorder:
        yield recorder


def scoped_secret_service_without_secrets(session_engine: Engine | None = None) -> ScopedSecretResolver:
    """Use an empty user store, or server-only mode for fixtures without a Sessions engine."""
    user_store = (
        UserSecretStore(engine=session_engine, master_key="secret-service-of-a-test-master-key")
        if session_engine is not None
        else Mock(spec_set=UserSecretStore)
    )
    service = WebSecretService(user_store=user_store, server_store=ServerSecretStore(()), user_secrets_enabled=session_engine is not None)
    return ScopedSecretResolver(service, "local", secret_recorder_factory=recorded_scoped_secret_accesses)


PROMPT_KEY = "OPENROUTER_API_KEY"
PROMPT_KEY_RULE = SecretWiringRuleSettings(secret=PROMPT_KEY, component_type="transform", plugin="llm", option_key="api_key")


def scoped_secret_service_for_inline_prompt() -> ScopedSecretResolver:
    """Admit only the test provider key so file prompt checks run with a complete LLM configuration."""
    service = Mock(spec_set=WebSecretService)
    service.list_refs.return_value = [SecretInventoryItem(PROMPT_KEY, "server", True)]
    service.has_ref.side_effect = lambda user_id, name, **kwargs: name == PROMPT_KEY
    key = ResolvedSecret(name=PROMPT_KEY, value="test-key", scope="server", fingerprint="b" * 64)
    service.resolve.side_effect = lambda user_id, name, **kwargs: key if name == PROMPT_KEY else None
    return ScopedSecretResolver(service, "local", secret_recorder_factory=recorded_scoped_secret_accesses)
