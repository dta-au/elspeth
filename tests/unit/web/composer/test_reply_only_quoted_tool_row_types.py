"""A reply-only quote reads only exact-string tool rows from their real producers."""

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from elspeth.contracts.composer_messages import ToolResultMessage, lower_for_provider
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from tests.unit.web.composer.test_turn_effects import _evidence


def test_reply_only_quoted_tool_result_requires_exact_id_and_content():
    from elspeth.contracts.plugin_assistance import ComposerHint
    from elspeth.web.composer.context_budget import CONTEXT_BUDGET_TOOL_RESULT_STUB
    from elspeth.web.composer.context_budget_apply import stubbed_tool_message
    from elspeth.web.composer.hint_projection import project_request_messages
    from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
    from elspeth.web.composer.prompt_guard_rendering import json_content_parts
    from elspeth.web.composer.service import _REPLY_ONLY_HISTORY_PREFIX, _reply_only_messages

    schema = PlannerPluginContract(
        plugin_id="source/csv",
        schema_hash="schema",
        json_schema={"type": "object"},
        knob_schema={"fields": []},
        composer_hints=(ComposerHint("Keep"), ComposerHint("Inspect", frozenset({"inspect_source"}))),
    )
    content = json.dumps({"success": True, "validation": {}, "affected_nodes": [], "version": 1, "data": schema.to_dict()})
    row = ToolResultMessage(
        "schema-result", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.PLANNER_SCHEMA)
    )
    (fully_offered,) = project_request_messages([row], frozenset({"inspect_source"}))
    (projected,) = project_request_messages([row], frozenset())
    stubbed = stubbed_tool_message(projected)
    assert row.content == content
    assert json.loads(fully_offered.content) == json.loads(content) | {"data": schema.to_dict() | {"composer_hints": ["Keep", "Inspect"]}}
    assert json.loads(projected.content) == json.loads(content) | {"data": schema.to_dict() | {"composer_hints": ["Keep"]}}
    assert stubbed.content == CONTEXT_BUDGET_TOOL_RESULT_STUB
    assert project_request_messages([stubbed], frozenset()) == [stubbed]

    for result in (row, fully_offered, projected, stubbed):
        (wire,) = lower_for_provider([result]).messages
        assert type(wire["tool_call_id"]) is str and wire["tool_call_id"] == "schema-result"
        assert type(wire["content"]) is str and wire["content"] == result.content
        (quote,) = _reply_only_messages([result], turn_evidence=_evidence())
        assert quote.role == "user"
        envelope = quote.content.removeprefix(_REPLY_ONLY_HISTORY_PREFIX)
        assert json.JSONDecoder().raw_decode(envelope)[0] == wire

    # Even a size substitute without content partitions has a mandatory transport binding.
    assert stubbed.content_parts is None
    for field, value in (("tool_call_id", 7), ("content", [{"type": "text", "text": "invalid row"}])):
        with pytest.raises(AuditIntegrityError, match="Invalid tool result call ID or content"):
            replace(stubbed, **{field: value})
        for missing in (False, True):
            projection = lower_for_provider([stubbed])
            (wire,) = projection.messages
            if missing:
                del wire[field]
            else:
                wire[field] = value
            with pytest.raises(AuditIntegrityError, match="Tool result changed before physical dispatch"):
                projection.evidence.for_transport(projection.messages)
            with (
                patch("elspeth.web.composer.service.lower_for_provider", return_value=projection),
                pytest.raises(AuditIntegrityError, match="Quoted tool result requires an exact string call ID and content"),
            ):
                _reply_only_messages([stubbed], turn_evidence=_evidence())
