"""Integral doubles in proposed pipeline settings survive commit and replay."""

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.pipeline_commit import PipelineDispatchAuditBinding, _validate_exact_canonical_json
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation
from tests.integration.web.composer.test_freeform_proposal_prevalidation import _raw_tool_turn
from tests.integration.web.composer.test_proposal_admission import _accept, _compose, _executed_dispatch, _pipeline_args, _workspace


def _threshold_pipeline(tmp_path: Path, session_id: UUID, blob_id: UUID, threshold: float) -> dict[str, Any]:
    pipeline = _pipeline_args(tmp_path, session_id, blob_id)
    schema = {"mode": "fixed", "fields": ["value: float"]}
    pipeline["source"]["options"]["schema"] = schema
    pipeline["source"]["on_success"] = "rows"
    # Gate conditions are text. The summary carries the same threshold as a JSON number.
    pipeline["nodes"] = [
        {
            "id": "above",
            "node_type": "gate",
            "input": "rows",
            "condition": f"row['value'] >= {threshold!r}",
            "routes": {"true": "selected", "false": "discard"},
            "on_error": "discard",
        },
        {
            "id": "summary",
            "node_type": "aggregation",
            "plugin": "batch_threshold_summary",
            "input": "selected",
            "on_success": "main",
            "on_error": "discard",
            "trigger": {"count": 2},
            "output_mode": "transform",
            "options": {
                "schema": schema,
                "value_field": "value",
                "thresholds": [{"name": "large", "operator": ">=", "value": threshold}],
            },
        },
    ]
    return pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [1e15, float(2**53), 1e17, -1e17, 1e21])
async def test_accept_and_reload_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: float) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        pipeline = _threshold_pipeline(tmp_path, ws.session.id, ws.source_id, threshold)
        await _compose(ws, _raw_tool_turn("pipeline", "set_pipeline", pipeline))
        (proposal,) = await ws.sessions.list_composition_proposals(ws.session.id)
        response = _accept(ws, proposal)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "committed"

        (stored,) = await ws.sessions.list_composition_proposals(ws.session.id)
        _, envelope = _executed_dispatch(ws, stored)
        binding = PipelineDispatchAuditBinding.from_stored_invocation(StoredToolInvocation.from_envelope(envelope))
        assert binding.tool_call_id == proposal.tool_call_id
        replay = _accept(ws, stored)
        assert replay.status_code == 200, replay.text
        assert replay.json()["status"] == "committed"
        state = await ws.sessions.get_current_state(ws.session.id)
        value = state.nodes[1]["options"]["thresholds"][0]["value"]
        assert type(value) is float and value == threshold
        shown = ws.client.get(f"/api/sessions/{ws.session.id}/state")
        assert shown.status_code == 200, shown.text
        assert shown.json()["id"] == str(state.id)
        visible_value = shown.json()["nodes"][1]["options"]["thresholds"][0]["value"]
        assert type(visible_value) is float and visible_value == threshold


@pytest.mark.asyncio
@pytest.mark.parametrize("integer", [100000000000000000, 100000000000000001])
async def test_tool_integer_outside_the_safe_range_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, integer: int) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        pipeline = _threshold_pipeline(tmp_path, ws.session.id, ws.source_id, integer)
        result = await _compose(ws, _raw_tool_turn("pipeline", "set_pipeline", pipeline))
        (call,) = result.tool_invocations
        assert call.error_class == "IntegerDomainError"
        assert not await ws.sessions.list_composition_proposals(ws.session.id)


def test_dispatch_rejects_an_integer_that_would_round_to_the_threshold() -> None:
    original = canonical_json({"threshold": 1e17})
    damaged = original.replace("100000000000000000", "100000000000000001")
    with pytest.raises(AuditIntegrityError, match="cannot be read under the JSON resource bounds and canonical number rules") as caught:
        _validate_exact_canonical_json(damaged)
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)
    assert "not the canonical form of a double" in str(caught.value.__cause__)
