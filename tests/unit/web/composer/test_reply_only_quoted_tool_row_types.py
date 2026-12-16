"""A reply-only quote reads only exact-string tool rows from their real producers."""

import json

import pytest

from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from tests.unit.web.composer.test_turn_effects import _evidence


def test_reply_only_quoted_tool_result_requires_exact_id_and_content():
    from elspeth.contracts.plugin_assistance import ComposerHint
    from elspeth.contracts.prompt_guard import detach_prompt_guard_evidence
    from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB
    from elspeth.web.composer.context_budget_apply import stubbed_tool_message
    from elspeth.web.composer.hint_projection import project_request_messages
    from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
    from elspeth.web.composer.prompt_guard_rendering import json_content_parts
    from elspeth.web.composer.service import _REPLY_ONLY_HISTORY_PREFIX, _reply_only_messages
    from elspeth.web.composer.tool_result_message import build_tool_result_message

    schema = PlannerPluginContract(
        plugin_id="source/csv",
        schema_hash="schema",
        json_schema={"type": "object"},
        knob_schema={"fields": []},
        composer_hints=(ComposerHint("Keep"), ComposerHint("Inspect", frozenset({"inspect_source"}))),
    )
    content = json.dumps({"success": True, "validation": {}, "affected_nodes": [], "version": 1, "data": schema.to_dict()})
    row = build_tool_result_message(
        "schema-result", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.PLANNER_SCHEMA)
    )
    (fully_offered,) = project_request_messages([row], frozenset({"inspect_source"}))
    (projected,) = project_request_messages([row], frozenset())
    stubbed = stubbed_tool_message(projected)
    assert row["content"] == content
    assert json.loads(fully_offered["content"]) == json.loads(content) | {
        "data": schema.to_dict() | {"composer_hints": ["Keep", "Inspect"]}
    }
    assert json.loads(projected["content"]) == json.loads(content) | {"data": schema.to_dict() | {"composer_hints": ["Keep"]}}
    assert stubbed["content"] == CONTEXT_BUDGET_TOOL_RESULT_STUB
    assert project_request_messages([stubbed], frozenset()) == [stubbed]

    for result in (row, fully_offered, projected, stubbed):
        (wire,) = detach_prompt_guard_evidence([result]).messages
        assert type(wire["tool_call_id"]) is str and wire["tool_call_id"] == "schema-result"
        assert type(wire["content"]) is str and wire["content"] == result["content"]
        (quote,) = _reply_only_messages([result], turn_evidence=_evidence())
        assert quote["role"] == "user"
        envelope = quote["content"].removeprefix(_REPLY_ONLY_HISTORY_PREFIX)
        assert json.JSONDecoder().raw_decode(envelope)[0] == wire

    # The size substitute has no content partition. Tool binding admission still runs before quoting.
    for field, value in (("tool_call_id", 7), ("content", [{"type": "text", "text": "invalid row"}])):
        with pytest.raises(AuditIntegrityError, match="Tool result binding requires an exact string call ID and content"):
            _reply_only_messages([{**stubbed, field: value}], turn_evidence=_evidence())
        missing = dict(stubbed)
        del missing[field]
        with pytest.raises(AuditIntegrityError, match="Tool result binding requires an exact string call ID and content"):
            _reply_only_messages([missing], turn_evidence=_evidence())
