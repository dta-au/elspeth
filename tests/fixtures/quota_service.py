"""Session service with real quota admission for ledger and prompt guard tests."""

from pathlib import Path
from typing import Any

import structlog
from sqlalchemy.engine import Engine

from elspeth.contracts.chargeable_admission import ChargeableAdmissionPolicy
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.fenced_session import seed_token_policies

_REQUIRED = ChargeableAdmissionPolicy(identity_token_quota_configured=True, secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash)


def _quota_service(tmp_path: Path, **recorder: Any) -> tuple[Engine, SQLiteLocalSessionOperationAuthority, SessionServiceImpl]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
        grant_test_pipeline_user(conn, identity_id="alice")
        seed_token_policies(conn, identity_id="alice")
    authority = SQLiteLocalSessionOperationAuthority(engine)
    service = SessionServiceImpl(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
        session_operation_authority=authority,
        chargeable_admission_policy=_REQUIRED,
        **recorder,
    )
    return engine, authority, service
