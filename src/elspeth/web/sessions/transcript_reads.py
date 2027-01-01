"""Chat row admission and payload-free private custody checks."""

import json
from typing import TypeGuard
from uuid import UUID

from sqlalchemy import ColumnElement, Connection, case, exists, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import RowMapping

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.tool_calls import (
    PROVIDER_TOOL_CALL_ID_MAX_LENGTH,
    StoredAssistantToolCall,
    is_utf8_encodable,
    is_valid_provider_replay_tool_call_id,
)
from elspeth.web.composer.diagnostic_evidence import DIAGNOSTIC_EVIDENCE_KIND
from elspeth.web.sessions.models import chat_messages_table
from elspeth.web.sessions.protocol import ChatMessageRecord
from elspeth.web.sessions.time_normalization import restore_utc


def _assistant_calls(value: object) -> TypeGuard[list[StoredAssistantToolCall]]:
    if type(value) is not list or not value:
        return False
    seen: set[str] = set()
    for call in value:
        if type(call) is not dict or call.keys() != {"id", "type", "function", "strict_sent", "wire_conformant"}:
            return False
        identity = call["id"]
        if not is_valid_provider_replay_tool_call_id(identity) or identity in seen or call["type"] != "function":
            return False
        if len(identity) > PROVIDER_TOOL_CALL_ID_MAX_LENGTH or not is_utf8_encodable(identity):
            return False
        seen.add(identity)
        if any(call[key] is not None and type(call[key]) is not bool for key in ("strict_sent", "wire_conformant")):
            return False
        fn = call["function"]
        if type(fn) is not dict or fn.keys() != {"name", "arguments"} or type(fn["name"]) is not str or type(fn["arguments"]) is not str:
            return False
        if not fn["name"].strip() or not is_utf8_encodable(fn["name"]) or not is_utf8_encodable(fn["arguments"]):
            return False
        try:
            if type(json.loads(fn["arguments"])) is not dict:
                return False
        except (ValueError, RecursionError):
            return False
    return True


class UnreadableAssistantCalls(AuditIntegrityError): ...


def read_assistant_calls(value: object) -> list[StoredAssistantToolCall] | None:
    """Admit the writer's exact shape without re-serializing the display arguments."""
    if value is None or _assistant_calls(value):
        return value
    raise UnreadableAssistantCalls("Stored assistant tool calls are unreadable")


def chat_message_from_row(row: RowMapping, *, operation_id: str | None = None, for_listing: bool = False) -> ChatMessageRecord:
    if operation_id is not None and (row["role"] != "user" or row["writer_principal"] != "route_user_message"):
        raise AuditIntegrityError("Tier 1: message ingress receipt is attached to a non-user message")
    calls = row["tool_calls"]
    content = row["content"]
    raw_content = row["raw_content"]
    if row["role"] == "assistant":
        try:
            calls = read_assistant_calls(calls)
        except AuditIntegrityError:
            if not for_listing:
                raise
            content = content or "The saved tool calls could not be read."
            raw_content = None
            calls = None
    return ChatMessageRecord(
        id=UUID(row["id"]),
        session_id=UUID(row["session_id"]),
        role=row["role"],
        content=content,
        raw_content=raw_content,
        tool_calls=calls,
        created_at=restore_utc(row["created_at"]),
        sequence_no=row["sequence_no"],
        composition_state_id=UUID(row["composition_state_id"]) if row["composition_state_id"] else None,
        writer_principal=row["writer_principal"],
        tool_call_id=row["tool_call_id"],
        parent_assistant_id=UUID(row["parent_assistant_id"]) if row["parent_assistant_id"] else None,
        operation_id=UUID(operation_id) if operation_id is not None else None,
        assistant_calls_unavailable=row["role"] == "assistant" and calls is None and row["tool_calls"] is not None,
    )


def non_private_message_predicate(dialect_name: str) -> ColumnElement[bool]:
    """Recognize private kind in every slot before hydrating payload columns."""
    calls = chat_messages_table.c.tool_calls
    if dialect_name == "sqlite":
        slots = func.json_each(calls).table_valued("value", "type")
        kind = case((slots.c.type == "object", func.json_extract(slots.c.value, "$._kind")), else_=None)
    elif dialect_name == "postgresql":
        document = sql_cast(calls, JSONB)
        array = case((func.jsonb_typeof(document) == "array", document), else_=func.jsonb_build_array())
        slots = func.jsonb_array_elements(array).table_valued("value")
        kind = sql_cast(slots.c.value, JSONB)["_kind"].as_string()
    else:
        raise AuditIntegrityError("Private evidence reads require a qualified SQLite or PostgreSQL dialect")
    return ~exists(select(1).select_from(slots).where(kind == DIAGNOSTIC_EVIDENCE_KIND))


def validate_transcript_private_custody(conn: Connection, session_id: str) -> None:
    """Require dedicated Composer custody and a call locator for private evidence."""
    calls = chat_messages_table.c.tool_calls
    count: ColumnElement[int]
    if conn.dialect.name == "sqlite":
        count = func.json_array_length(calls)
    elif conn.dialect.name == "postgresql":
        document = sql_cast(calls, JSONB)
        count = case((func.jsonb_typeof(document) == "array", func.jsonb_array_length(document)), else_=0)
    else:
        raise AuditIntegrityError("Private evidence reads require a qualified SQLite or PostgreSQL dialect")
    damaged = conn.execute(
        select(chat_messages_table.c.id)
        .where(
            chat_messages_table.c.session_id == session_id,
            ~non_private_message_predicate(conn.dialect.name),
            or_(
                chat_messages_table.c.role != "audit",
                chat_messages_table.c.writer_principal != "compose_loop",
                count != 1,
                chat_messages_table.c.private_call_operation_id.is_(None),
            ),
        )
        .limit(1)
    ).first()
    if damaged is not None:
        raise AuditIntegrityError("Private Composer evidence requires a dedicated Composer audit row")
