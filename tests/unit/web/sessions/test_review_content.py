"""Draft and approval checks for text that a review card displays."""

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tools._common import _resolver_owned_interpretation_requirement_error
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM
from elspeth.web.sessions.converters import state_from_record
from tests.helpers.tool_calls import handle_request_interpretation_review
from tests.unit.web.composer.test_request_interpretation_review_tool import _gate_decision_node, _now, _provenance_kwargs, _state_with
from tests.unit.web.sessions.test_interpretation_events_routes import (
    _post,
    _seed_session_with_pending_event,
    _seed_session_with_source_pending_event,
)

_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


async def _pending(test_client, kind, draft):
    if kind is InterpretationKind.INVENTED_SOURCE:
        return await _seed_session_with_source_pending_event(test_client, draft=draft)
    if kind is InterpretationKind.PIPELINE_DECISION:
        node = _state_with(_gate_decision_node("g", draft=draft)).to_dict()["nodes"][0]
        return await _seed_session_with_pending_event(
            test_client, node=node, kind=kind, user_term=GATE_CONDITION_AUTHORED_USER_TERM, llm_draft=draft
        )
    return await _seed_session_with_pending_event(test_client, llm_draft=draft)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [InterpretationKind.INVENTED_SOURCE, InterpretationKind.PIPELINE_DECISION])
@pytest.mark.parametrize("provided", [False, True], ids=["staged", "submitted"])
@pytest.mark.parametrize("credential", [False, True], ids=["literal", "credential"])
async def test_review_request_checks_the_effective_draft(test_client, kind, provided, credential):
    draft = f"label\n{_KEY}\n" if credential else 'label\nKeep {{ a }} and {"a":{"b":1}}\f\x1b\n'
    seeded = await _pending(test_client, kind, draft)
    event = seeded["event"]
    service = test_client.app.state.session_service
    arguments = {"kind": kind.value, "affected_node_id": event.affected_node_id, "user_term": event.user_term}
    if provided:
        arguments["llm_draft"] = draft
    request = handle_request_interpretation_review(
        arguments,
        state_from_record(seeded["state"]),
        session_id=seeded["session_id"],
        composition_state_id=seeded["state"].id,
        tool_call_id="repeat_review",
        now=_now(),
        per_term_cap=3,
        per_session_day_cap=10,
        create_pending_interpretation_event=service.create_pending_interpretation_event,
        list_interpretation_events=service.list_interpretation_events,
        **_provenance_kwargs(),
    )
    if credential:
        with pytest.raises(ToolArgumentError) as refused:
            await request
        assert refused.value.code == "semantic_rule"
        assert "credential" in str(refused.value)
        assert _KEY not in str(refused.value)
    else:
        result = await request
        assert result.success and result.data["event_id"] == str(event.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [InterpretationKind.INVENTED_SOURCE, InterpretationKind.PIPELINE_DECISION, InterpretationKind.VAGUE_TERM])
async def test_approval_refusal_explains_the_rule_without_echoing_the_draft(test_client, kind):
    draft = "A {{ private_term }}." if kind is InterpretationKind.VAGUE_TERM else f"label\n{_KEY}\n"
    seeded = await _pending(test_client, kind, draft)
    event = seeded["event"]
    sid = seeded["session_id"]
    response = await _post(test_client, f"/api/sessions/{sid}/interpretations/{event.id}/resolve", json={"choice": "accepted_as_drafted"})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "interpretation_content_refused"
    assert ("template metacharacters" if kind is InterpretationKind.VAGUE_TERM else "secret key") in detail["message"]
    assert _KEY not in response.text and "private_term" not in response.text
    service = test_client.app.state.session_service
    assert (await service.get_current_state(sid)).id == seeded["state"].id
    assert [item.id for item in await service.list_interpretation_events(sid, status="pending")] == [event.id]


@pytest.mark.asyncio
async def test_term_definition_refuses_template_braces_at_staging_and_amendment(test_client):
    draft = "Say {{ private_term }}."
    row = {"kind": "vague_term", "user_term": "cool", "draft": draft}
    refusal = _resolver_owned_interpretation_requirement_error({"interpretation_requirements": [row]}, tool_name="upsert_node")
    assert refusal is not None and "template metacharacters" in refusal and "private_term" not in refusal
    seeded = await _seed_session_with_pending_event(test_client)
    url = f"/api/sessions/{seeded['session_id']}/interpretations/{seeded['event'].id}/resolve"
    response = await _post(test_client, url, json={"choice": "amended", "amended_value": draft})
    assert response.status_code == 422
    assert "template metacharacters" in response.json()["detail"][0]["msg"]
    accepted = await _post(test_client, url, json={"choice": "amended", "amended_value": "Say hello."})
    assert accepted.status_code == 200, accepted.text
