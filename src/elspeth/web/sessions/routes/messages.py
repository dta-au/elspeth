from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Annotated

from fastapi import Response
from pydantic import ValidationError

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.stored_tool_invocation import require_readable_stored_tool_invocations
from elspeth.web.composer.visible_tool_event import VISIBLE_RESPONSE_GAP_KIND, recorded_call_status, validate_visible_response_gap
from elspeth.web.sessions.protocol import ChatMessageRecord, CompositionRejectionEventRecord
from elspeth.web.sessions.schemas import ChatMessageSegmentResponse, ComposerOperationAcceptedResponse

from ._helpers import (
    AUDIT_GRADE_VIEW_QUERY_ARG_ALLOWLIST,
    UUID,
    APIRouter,
    ChatMessageResponse,
    Depends,
    HTTPException,
    Query,
    Request,
    UserIdentity,
    WebRateLimiter,
    _composer_conversation_messages,
    _composer_conversation_or_llm_audit_messages,
    _composer_conversation_or_tool_messages,
    _composer_conversation_tool_or_llm_audit_messages,
    _message_response,
    _rejections_by_tool_call_id,
    _tool_call_outcome,
    _ToolCallOutcome,
    _verify_session_ownership,
    get_rate_limiter,
    require_pipeline_user,
)
from .composer.operations import admit, parse_message_body
from .diagnostics import register_diagnostic_routes
from .end_review_view import END_REVIEW_ROWS_OMITTED_HEADER, with_end_review_rows


def _require_listed_call_status(row: ChatMessageRecord) -> None:
    """The opt-in audit view also lists public calls without a companion."""
    entries = row.tool_calls or ()
    public = [entry for entry in entries if entry.get("_kind") == "llm_call_audit"]
    gaps = [entry for entry in entries if entry.get("_kind") == VISIBLE_RESPONSE_GAP_KIND]
    if gaps:
        if len(entries) != 2 or len(public) != 1:
            raise AuditIntegrityError("Detached visible response gap")
        validate_visible_response_gap(gaps[0], public[0])
        return
    for envelope in public:
        call = envelope.get("call")
        if (type(call) is not dict and type(call) is not MappingProxyType) or "status" not in call:
            raise AuditIntegrityError("Public call lacks a status")
        recorded_call_status(call["status"])


def _unavailable_result(row: ChatMessageRecord) -> ChatMessageResponse:
    # Keep the page position without publishing a result, receipt,
    # raw text, rejection or state link from the refused row.
    content = '{"error_type":"tool_result_unavailable"}'
    return ChatMessageResponse(
        id=str(row.id),
        session_id=str(row.session_id),
        operation_id=str(row.operation_id) if row.operation_id is not None else None,
        role=row.role,
        content=content,
        segments=[ChatMessageSegmentResponse(kind="text", content=content)],
        created_at=row.created_at,
        tool_call_id=row.tool_call_id,
        parent_assistant_id=str(row.parent_assistant_id) if row.parent_assistant_id is not None else None,
        sequence_no=row.sequence_no,
    )


def _project_listing(
    messages: Sequence[ChatMessageRecord],
    page: Sequence[ChatMessageRecord],
    *,
    state_versions_by_id: Mapping[str, int],
    include_raw_content: bool,
    rejections: Mapping[str, CompositionRejectionEventRecord] | None,
    first_page_view: Sequence[ChatMessageRecord] | None = None,
) -> tuple[list[ChatMessageResponse], int]:
    """Isolate unreadable displays without attributing a result to the assistant.

    A tool row and its assistant can be on different pages. Render the requested
    tool rows first, using the same display admission for outcome-only reads.
    A failed binding withholds that row and its outcome together.
    """
    from elspeth.web.composer.hint_projection import read_tool_evidence, require_bound_tool_display

    assistant_ids = {row.id for row in page if row.role == "assistant"}
    tool_ids = {row.id for row in page if row.role == "tool"}
    audit_ids = {row.id for row in page if row.role == "audit"}
    # Only the first page reports audits absent from the entire view. Both
    # sequences are in transcript order, so keep just the next listed ID.
    listed_audits = (row.id for row in first_page_view or () if row.role == "audit")
    next_listed = next(listed_audits, None)
    tools: dict[UUID, ChatMessageResponse] = {}
    outcomes: dict[UUID, dict[str, _ToolCallOutcome]] = {}
    unreadable: dict[UUID, set[str]] = {}
    unreadable_audits: set[UUID] = set()
    unavailable = sum(row.assistant_calls_unavailable for row in page)
    for row in messages:
        if row.role not in ("tool", "audit"):
            continue
        try:
            if row.role == "audit":
                listed = row.id == next_listed
                if listed:
                    next_listed = next(listed_audits, None)
                if row.id not in audit_ids and (first_page_view is None or listed):
                    continue
                require_readable_stored_tool_invocations((row,))
                continue
            parent = row.parent_assistant_id
            if row.id not in tool_ids and parent not in assistant_ids:
                continue
            evidence = read_tool_evidence(row)
            if row.id in tool_ids:
                tools[row.id] = _message_response(
                    row, include_raw_content=include_raw_content, rejections=rejections, tool_evidence=evidence
                )
            else:
                require_bound_tool_display(row.content, evidence)
            if parent is not None and parent in assistant_ids and row.tool_call_id is not None:
                outcomes.setdefault(parent, {})[row.tool_call_id] = _tool_call_outcome(row, evidence, state_versions_by_id)
        except (AuditIntegrityError, ValidationError):
            unavailable += 1
            if row.role == "audit":
                if row.id in audit_ids:
                    unreadable_audits.add(row.id)
                continue
            if row.parent_assistant_id is not None and row.tool_call_id is not None:
                unreadable.setdefault(row.parent_assistant_id, set()).add(row.tool_call_id)
            if row.id in tool_ids:
                tools[row.id] = _unavailable_result(row)
    listing: list[ChatMessageResponse] = []
    for row in page:
        if row.role == "tool":
            listing.append(tools[row.id])
            continue
        if row.role == "audit":
            if row.id in unreadable_audits:
                listing.append(_unavailable_result(row))
                continue
            try:
                _require_listed_call_status(row)
                listing.append(_message_response(row, include_raw_content=include_raw_content, rejections=rejections))
            except (AuditIntegrityError, ValidationError):
                unavailable += 1
                listing.append(_unavailable_result(row))
            continue
        listing.append(
            _message_response(
                row,
                include_raw_content=include_raw_content,
                tool_outcomes=outcomes.get(row.id),
                unavailable_calls=unreadable.get(row.id),
                rejections=rejections,
            )
        )
    return listing, unavailable


def _requests_audit_grade_messages_view(
    *,
    include_tool_rows: bool,
    include_llm_audit: bool,
    include_raw_content: bool,
    include_rejection_reasons: bool,
) -> bool:
    return include_tool_rows or include_llm_audit or include_raw_content or include_rejection_reasons


def register_message_routes(router: APIRouter) -> None:
    register_diagnostic_routes(router)

    @router.post("/{session_id}/messages", response_model=ComposerOperationAcceptedResponse, status_code=202)
    async def send_message(
        session_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        rate_limiter: Annotated[WebRateLimiter, Depends(get_rate_limiter)],
    ) -> ComposerOperationAcceptedResponse:
        body = await parse_message_body(request, session_id, user)
        return await admit(request, session_id, body, user, rate_limiter, "compose_message")

    @router.get(
        "/{session_id}/messages",
        response_model=list[ChatMessageResponse],
    )
    async def get_messages(
        session_id: UUID,
        request: Request,
        response: Response,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        include_llm_audit: bool = Query(
            False,
            description=(
                "Include value-free LLM-call rows, their paired semantic planner-attempt rows, and END "
                "advisor-checkpoint pass rows (phase, pass_index, verdict, source, provider_attempts, "
                "publication_verdict). The X-Elspeth-End-Review-Rows-Omitted header counts stored END "
                "pass rows left out because they did not parse."
            ),
        ),
        include_raw_content: bool = Query(False),
        include_tool_rows: bool = Query(False),
        include_rejection_reasons: bool = Query(
            False,
            description=(
                "Audit-grade: attach, to tool rows, the unredacted reason a refused composer tool call "
                "returned to the planner (composition_rejection_events). Requires include_tool_rows=true."
            ),
        ),
    ) -> list[ChatMessageResponse]:
        """Get conversation history for a session.

        ``include_raw_content`` opts in to the assistant message's
        pre-synthesis prose (the model's actual final text when the
        empty-state synthesizer replaced the visible content). Default
        omits it — the SPA conversation channel does not need audit data.
        Eval/diagnosis tooling enables it to verify whether the model
        converged on useful output that the synthesizer hid.
        """
        session = await _verify_session_ownership(session_id, user, request)
        service = request.app.state.session_service
        if include_rejection_reasons and not include_tool_rows:
            # Rejections attach to tool rows; without them the opt-in would
            # return nothing and look like "no rejections". Refuse before the
            # access-log write so no audit-grade read is recorded or served.
            raise HTTPException(
                status_code=422,
                detail="include_rejection_reasons requires include_tool_rows=true",
            )
        if _requests_audit_grade_messages_view(
            include_tool_rows=include_tool_rows,
            include_llm_audit=include_llm_audit,
            include_raw_content=include_raw_content,
            include_rejection_reasons=include_rejection_reasons,
        ):
            audit_query_args = {key: value for key, value in request.query_params.items() if key in AUDIT_GRADE_VIEW_QUERY_ARG_ALLOWLIST}
            # The authority re-proves (session, principal, provider) against the
            # live row before writing, so the provider is the session's own —
            # ownership above already proved it equals the deployment's.
            await service.record_audit_grade_view_async(
                session_id=str(session.id),
                requesting_principal=user.user_id,
                auth_provider_type=session.auth_provider_type,
                request_path=request.url.path,
                query_args=audit_query_args,
                ip_address=request.client.host if request.client else None,
            )
        # Fetch before slicing so hidden audit rows cannot skew normal-chat
        # pagination. The service remains the durable audit store; this route
        # is the user-facing conversation channel. The eval harness can opt in
        # to paired LLM-call/planner-attempt sidecars. They contain bounded
        # model/usage/cost metadata and closed decision classifications, but
        # not raw prompts, provider reasoning artifacts, tool arguments,
        # candidate values, or tool results.
        messages = await service.get_messages(session.id, limit=None, include_private_evidence=False, for_listing=True)
        if include_tool_rows and include_llm_audit:
            conversation_messages = _composer_conversation_tool_or_llm_audit_messages(messages)
        elif include_tool_rows:
            conversation_messages = _composer_conversation_or_tool_messages(messages)
        elif include_llm_audit:
            conversation_messages = _composer_conversation_or_llm_audit_messages(messages)
        else:
            conversation_messages = _composer_conversation_messages(messages)
        if include_llm_audit:
            # END advisor-checkpoint pass rows, cut down to the six fields of
            # AdvisorEndReviewPassResponse; the header counts rows left out.
            llm_audit_view = with_end_review_rows(messages, conversation_messages)
            conversation_messages = list(llm_audit_view.messages)
            response.headers[END_REVIEW_ROWS_OMITTED_HEADER] = str(llm_audit_view.end_review_rows_omitted)
        paged_messages = conversation_messages[offset : offset + limit]
        # Per-call outcome stamping (elspeth-f5e6723133): project the Tier-1
        # role="tool" rows onto the assistant envelopes so the SPA can label
        # executed mutations as applied (with the resulting state version)
        # instead of describing every call as a lookup. Derived server-side
        # from durable rows — never from tool names. The version map is a
        # lean id/version projection, fetched only when tool rows exist.
        has_tool_rows = any(m.role == "tool" and m.tool_call_id is not None for m in messages)
        rejections = (
            _rejections_by_tool_call_id(await service.list_composition_rejection_events(session.id)) if include_rejection_reasons else None
        )
        listing, unavailable = _project_listing(
            messages,
            paged_messages,
            first_page_view=conversation_messages if offset == 0 else None,
            state_versions_by_id=await service.get_state_version_numbers(session.id) if has_tool_rows else {},
            include_raw_content=include_raw_content,
            rejections=rejections,
        )
        if unavailable:
            response.headers["X-Elspeth-Tool-Results-Unavailable"] = str(unavailable)
        return listing
