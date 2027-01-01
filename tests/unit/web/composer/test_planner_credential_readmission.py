"""A refused planner answer gets one transient re-request with complete accounting."""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.credential_material import MODEL_CREDENTIAL_REFUSAL_REREQUEST_NOTICE
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.tools._common import ToolContext
from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion
from tests.unit.web.composer.test_pipeline_planner_protocol_rejections import _credential_bearing_recovery_reply


@pytest.mark.asyncio
async def test_refused_answer_keeps_usage_and_cost_and_its_notice_is_one_request_only(tmp_path: Path, tool_context: ToolContext) -> None:
    completion = _ScriptedCompletion(
        _credential_bearing_recovery_reply(),
        _response(("list_sources", {})),
        _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})),
    )
    recorder = BufferingRecorder()

    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)

    assert len(completion.requests) == 3
    notice_counts = [
        sum(message.get("content") == MODEL_CREDENTIAL_REFUSAL_REREQUEST_NOTICE for message in request["messages"])
        for request in completion.requests
    ]
    assert notice_counts == [0, 1, 0]
    refused = recorder.llm_calls[0]
    assert refused.status is ComposerLLMCallStatus.MALFORMED_RESPONSE
    assert (refused.prompt_tokens, refused.completion_tokens, refused.total_tokens) == (10, 5, 15)
    assert refused.provider_cost == 0.01
    assert refused.model_returned is None
    assert refused.provider_request_id is None
    assert refused.reasoning_content is None and refused.reasoning_details is None
