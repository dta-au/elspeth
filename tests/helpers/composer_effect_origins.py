"""Provider custody for tests driving the admitted tool or file writer directly."""

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from uuid import uuid4

import structlog
from sqlalchemy import Connection, Engine, select

from elspeth.contracts.chargeable_admission import ChargeableAdmissionPolicy
from elspeth.contracts.composer_effect_receipts import ComposerToolCall, ToolEffectBinding
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.coordination.quota_authority import (
    TokenUsageEntry,
    begin_provider_attempt_on_connection,
    settle_provider_attempt_on_connection,
)
from elspeth.web.sessions.models import sessions_table
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.proposal_admission import stand_in_admission


def composer_origin(
    database: Engine | Connection, context: SessionOperationContext, tool_name: str, user_message_id: str | None
) -> ComposerToolCall:
    """Bind a settled, zero-token fixture call to this fence."""
    if isinstance(database, Connection) and not database.in_transaction():
        raise AssertionError("composer_origin requires an active transaction on a supplied Connection")
    sid = context.fence.session_id
    with database.begin() if isinstance(database, Engine) else nullcontext(database) as conn:
        if user_message_id is None:
            # Direct tool calls can have no route message. Use the synchronous
            # Sessions writer so the message and attempt share this transaction.
            sessions = SessionServiceImpl(conn.engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger(__name__))
            with sessions._session_write_lock(conn, sid):
                user_message_id = sessions._insert_chat_message(
                    conn,
                    session_id=sid,
                    role="user",
                    content=f"Please run {tool_name}.",
                    raw_content=None,
                    tool_calls=None,
                    sequence_no=sessions._reserve_sequence_range(conn, sid, count=1),
                    writer_principal="route_user_message",
                    composition_state_id=None,
                    tool_call_id=None,
                    parent_assistant_id=None,
                    created_at=datetime.now(UTC),
                    session_operation_context=context,
                )
        owner = conn.execute(select(sessions_table.c.user_id).where(sessions_table.c.id == sid)).scalar_one()
        grant_test_pipeline_user(conn, identity_id=owner)
        attempt = begin_provider_attempt_on_connection(
            conn, session_operation_context=context, source="composer", policy=ChargeableAdmissionPolicy(secret_wiring_hash="a" * 64)
        )
        # Direct tool fixtures dispatch no model request. Account for the
        # synthetic call on the same connection before exposing its binding.
        settle_provider_attempt_on_connection(
            conn,
            session_id=sid,
            attempt_id=attempt.attempt_id,
            entry=TokenUsageEntry(
                model="test/direct-tool",
                prompt_tokens=0,
                completion_tokens=0,
                cached_prompt_tokens=0,
                reasoning_tokens=0,
                recorded_at=attempt.started_at,
                call_id=attempt.attempt_id,
            ),
        )
    return ComposerToolCall(
        ToolEffectBinding(
            context.fence, attempt.attempt_id, user_message_id, str(uuid4()), tool_name, stand_in_admission(tool_name, sid).reference
        )
    )


def effect_binder(
    engine: Engine | None, context: SessionOperationContext | None, tool_name: str, user_message_id: str | None
) -> Callable[[], ComposerToolCall] | None:
    """Use the dispatcher's lazy binder only for session-backed calls."""
    if engine is None or context is None:
        return None
    return lambda: composer_origin(engine, context, tool_name, user_message_id)
