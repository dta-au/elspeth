"""Fallback tool rows as rendered by the session messages route."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.composer.audit import finish_arg_error, finish_cancelled, finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.state import CompositionState, PipelineMetadata, ValidationSummary
from elspeth.web.composer.tools import ToolResult
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.sessions.protocol import ChatMessageRecord
from elspeth.web.sessions.routes._helpers import _message_response
from tests.helpers.tool_calls import begin_dispatch


def completed_result(version: int, *, success: bool = True) -> dict[str, Any]:
    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=version)
    result = ToolResult(
        success=success,
        updated_state=state,
        validation=ValidationSummary(is_valid=True, errors=()),
        affected_nodes=(),
        post_call_hints=(ComposerHint("result text"),) if success else (),
    )
    return dict(result.to_dict())


def listed_tool_row(
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    status: Literal["success", "cancelled", "arg_error", "failed"] = "success",
    before: int = 1,
    after: int = 2,
    timing: tuple[datetime, datetime, int] | None = None,
    primary: bool = False,
) -> dict[str, Any]:
    audit = begin_dispatch(call_id, name, arguments, version_before=before, actor="composer")
    if status == "cancelled":
        invocation = finish_cancelled(audit, exc=asyncio.CancelledError())
    elif status == "arg_error":
        invocation = finish_arg_error(
            audit,
            error_class="ToolArgumentError",
            error_category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
            error_message="Tool arguments were rejected.",
        )
    else:
        payload = completed_result(after, success=status == "success")
        invocation = finish_success(audit, result_payload=payload, version_after=after)
    if timing is not None:
        start, end, latency = timing
        invocation = replace(invocation, started_at=start, finished_at=end, latency_ms=latency)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    session_id, parent = uuid4(), uuid4()
    if primary:
        assert status == "success" and after > before
        context = SessionOperationContext(SessionOperationFence(str(session_id), "operation", "lease", 1), SessionOperationKind.COMPOSE)
        event = VisibleToolEvent.capture(
            context=context,
            request_id=None,
            tool_call_id=call_id,
            tool_name=name,
            received_arguments=invocation.arguments_canonical,
            effective_arguments=invocation.arguments_canonical,
            selected_result=invocation.result_canonical,
            result_variant=ToolResultVariant.COMPLETED,
            display_arguments=envelope["invocation"]["arguments_canonical"],
            display_result=content,
        ).with_parent(str(parent))
    record = ChatMessageRecord(
        id=uuid4(),
        session_id=session_id,
        role="tool",
        content=content,
        created_at=invocation.finished_at,
        writer_principal="compose_loop",
        sequence_no=3,
        tool_calls=[event.to_envelope() if primary else envelope],
        composition_state_id=uuid4() if primary else None,
        tool_call_id=call_id,
        parent_assistant_id=parent,
    )
    return _message_response(record).model_dump(mode="json")
