"""Fenced session service and row helpers for compose persistence tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

import pytest
import structlog
from sqlalchemy import insert

from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.sessions.models import session_operation_fences_table
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.unit.web.conftest import _make_session as _make_session_row
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

_TEST_FENCE_NAMESPACE = UUID("6794cf0c-4b9d-40b9-ad19-d6f9afff30dd")


def _test_compose_context(session_id: str) -> SessionOperationContext:
    operation_id = str(uuid5(_TEST_FENCE_NAMESPACE, session_id))
    return SessionOperationContext(
        fence=SessionOperationFence(
            session_id=session_id,
            operation_id=operation_id,
            lease_token=f"test-compose-token-{operation_id}",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )


def _make_session(conn, *, session_id: str) -> None:
    """Create the legacy fixture row plus one live exact COMPOSE fence."""
    _make_session_row(conn, session_id=session_id)
    context = _test_compose_context(session_id)
    conn.execute(
        insert(session_operation_fences_table).values(
            session_id=session_id,
            operation_id=context.fence.operation_id,
            lease_token=context.fence.lease_token,
            operation_kind=context.operation_kind.value,
            owner_instance_id="persist-compose-turn-test-owner",
            operation_epoch=context.fence.operation_epoch,
            lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
            released_at=None,
        )
    )


@pytest.fixture
def service(engine, tmp_path) -> SessionServiceImpl:
    """Use the shared in-memory SQLite engine with fenced compose writes."""
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    instance = FencedSessionServiceHarness(
        engine,
        data_dir=tmp_path,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    persist = instance.persist_compose_turn

    def _persist_with_test_authority(**kwargs):
        if "session_operation_context" not in kwargs:
            kwargs["session_operation_context"] = _test_compose_context(kwargs["session_id"])
        return persist(**kwargs)

    instance.__dict__["persist_compose_turn"] = _persist_with_test_authority
    return instance
