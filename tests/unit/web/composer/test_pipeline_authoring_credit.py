"""Distinguish the exact authoring document from the inspected graph."""

import json
from pathlib import Path

import pytest

from elspeth.contracts.composer_planner_audit import ComposerPlannerAttemptOutcome, ComposerPlannerInformationClass
from elspeth.web.composer import pipeline_planner as planner
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.unit.web.composer.test_admitted_arguments import _bind
from tests.unit.web.composer.test_authoring_document_unavailable_caveat import _named_upload_state
from tests.unit.web.composer.test_authoring_reconciliation import _node, _state, _trained_context
from tests.unit.web.composer.test_pipeline_planner import _plan, _response_with_call_id, _ScriptedCompletion, _text_response

_READ = "get_pipeline_state"
_DOCUMENT = "set_pipeline_arguments"


@pytest.mark.parametrize("document", [False, True], ids=["whole-graph", "authoring-document"])
def test_only_whole_graph_supplies_state_and_components(document: bool) -> None:
    state = _state(nodes=(_node(node_id="classify", plugin="passthrough"),))
    arguments: dict[str, object] = {"component": _DOCUMENT} if document else {}
    call = planner._ParsedToolCall(
        call_id="read", name=_READ, raw_arguments=json.dumps(arguments), arguments=ReceivedToolArguments(arguments)
    )
    result = call_declared_tool(_READ, arguments, state, _trained_context())
    assert result.success
    admitted = admit_discovery_result(_READ, result)
    assert admitted.response is not None
    payload = admitted.response.to_wire()
    assert type(payload) is dict
    assert payload["nodes"][0]["id"] == "classify"
    if document:
        assert "source" in payload and "inspection" not in payload
    else:
        assert "sources" in payload and payload["inspection"]["resolved_component"] == "full"

    projection = _bind(_READ, arguments).admitted_arguments
    assert projection is not None
    resolved = planner._resolved_discovery_information_keys(_READ, projection, admitted)
    assert resolved == planner.planner_discovery_information_keys(call, state=state)
    (identity,) = resolved
    manifest = planner.PlannerInformationManifest(supplied=frozenset()).with_result(resolved, available=result.success)
    assert manifest.covers(identity) and manifest.supplies(identity)
    for key in ("pipeline.full", "pipeline.source", "pipeline.component:classify", "pipeline.component:out"):
        assert (manifest.covers(key), manifest.supplies(key)) == (not document, not document), (identity, key)
    if document:
        for prior in ("pipeline.current", "pipeline.full"):
            existing = planner.PlannerInformationManifest(supplied=frozenset({prior}))
            assert not existing.covers(identity) and not existing.supplies(identity)
    else:
        assert identity == "pipeline.full"


@pytest.mark.parametrize(
    ("selector", "product", "key"),
    [
        ("full", "node", "pipeline.component:full"),
        ("all", "output", "pipeline.component:all"),
        (" FULL ", "inspection", "pipeline.full"),
    ],
)
def test_requested_and_delivered_credit_follow_exact_component_before_alias(selector: str, product: str, key: str) -> None:
    state = _state(nodes=(_node(node_id="full", plugin="passthrough", output_name="all"),))
    arguments: dict[str, object] = {"component": selector}
    call = planner._ParsedToolCall("inspect", _READ, json.dumps(arguments), ReceivedToolArguments(arguments))
    result = call_declared_tool(_READ, arguments, state, _trained_context())
    assert result.success
    admitted = admit_discovery_result(_READ, result)
    assert admitted.response is not None
    payload = admitted.response.to_wire()
    assert type(payload) is dict and product in payload
    assert planner.planner_discovery_information_keys(call, state=state) == (key,)
    projection = _bind(_READ, arguments).admitted_arguments
    assert projection is not None
    assert planner._resolved_discovery_information_keys(_READ, projection, admitted) == (key,)


@pytest.mark.asyncio
@pytest.mark.parametrize("product", ["whole", "authoring", "unavailable"])
async def test_notice_and_attempt_follow_actual_information(tmp_path: Path, product: str) -> None:
    # Same named upload in both the failing read and its whole-state control.
    state = (
        _state(nodes=(_node(node_id="classify", plugin="passthrough"),)) if product == "authoring" else _named_upload_state(missing_id=True)
    )
    completion = _ScriptedCompletion(
        _response_with_call_id("inspect", _READ, {} if product == "whole" else {"component": _DOCUMENT}),
        _response_with_call_id("followup", _READ, {"component": "classify"}),
        _text_response("I cannot propose a change."),
    )
    recorder = BufferingRecorder()
    with pytest.raises(planner.PlannerDeclined):
        await _plan(
            tmp_path=tmp_path,
            tool_context=_trained_context(),
            completion=completion,
            recorder=recorder,
            current_state=state,
            information_aware=True,
        )
    initial, after_read, after_node = completion.requests
    manifest = json.loads(initial["messages"][-1]["content"])["information_manifest"]
    assert manifest["unresolved"] == []
    assert manifest["supplied"]["pipeline_state"] == "current_projection"
    first, second = [json.loads(message["content"]) for message in after_node["messages"] if message["role"] == "tool"]
    assert second["success"] and second["data"]["node"]["id"] == "classify"
    if product == "unavailable":
        assert not first["success"]
        assert any(error["error_code"] == "round_trip_unavailable" for error in first["validation"]["errors"])
    elif product == "whole":
        assert first["success"] and first["data"]["inspection"]["resolved_component"] == "full"
    else:
        assert first["success"] and "source" in first["data"] and "inspection" not in first["data"]

    notices = [
        sum(message.get("content") == planner._ALL_INFORMATION_GAPS_CLOSED_NOTICE for message in request["messages"])
        for request in (after_read, after_node)
    ]
    assert notices == ([0, 0] if product == "unavailable" else [1, 2])
    read, node = [attempt for attempt in recorder.planner_attempts if attempt.outcome is ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED]
    assert node.requested_information == (ComposerPlannerInformationClass.PIPELINE_COMPONENT,)
    assert node.new_information == ()
    if product == "whole":
        assert read.requested_information == (ComposerPlannerInformationClass.PIPELINE_FULL,)
        assert read.new_information == ()
    else:
        (requested,) = read.requested_information
        assert requested is ComposerPlannerInformationClass.PIPELINE_AUTHORING_DOCUMENT
        assert read.new_information == ((requested,) if product == "authoring" else ())
        assert read.to_dict()["requested_information"] == ["pipeline.authoring_document"]
        assert read.to_dict()["new_information"] == (["pipeline.authoring_document"] if product == "authoring" else [])
