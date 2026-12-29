"""Persist a completed assistant call and its matching result for session tests."""

from uuid import UUID

from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocationEnvelope
from elspeth.web.sessions.protocol import ChatMessageRecord, SessionServiceProtocol
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import begin_dispatch


def stored_result(call_id: str, name: str) -> tuple[str, StoredToolInvocationEnvelope]:
    dispatch = begin_dispatch(call_id, name, {}, version_before=1, actor="compose_loop")
    invocation = finish_success(dispatch, result_payload={"success": True}, version_after=1)
    return redacted_tool_invocation_content_and_envelope(invocation)


async def store_tool_turn(
    service: SessionServiceProtocol,
    session_id: UUID,
    narration: str,
    *,
    call_id: str,
    name: str,
    state_id: UUID | None = None,
) -> tuple[ChatMessageRecord, ChatMessageRecord]:
    display, envelope = stored_result(call_id, name)
    async with acquire_compose_context(service, session_id) as context:
        assistant = await service.add_message(
            session_id,
            "assistant",
            narration,
            writer_principal="compose_loop",
            tool_calls=[
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                    "strict_sent": None,
                    "wire_conformant": None,
                }
            ],
            composition_state_id=state_id,
            session_operation_context=context,
        )
        tool = await service.add_message(
            session_id,
            "tool",
            display,
            tool_calls=[envelope],
            writer_principal="compose_loop",
            tool_call_id=call_id,
            parent_assistant_id=assistant.id,
            composition_state_id=state_id,
            session_operation_context=context,
        )
    return assistant, tool
