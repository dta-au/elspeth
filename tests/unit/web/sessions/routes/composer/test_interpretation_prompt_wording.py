"""A term card supplies literal words at each reference in the prompt."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    ASK,
    DRAFT,
    VAGUE,
    Call,
    _client,
    _decided,
    _message,
    _session,
    _stop_asking,
)
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import _open_cards
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import (
    NODE,
    _accept,
    _Harness,
    _only_pending_proposal,
)
from tests.unit.web.sessions.test_interpretation_events_routes import _llm_node, _post, _seed_session_with_pending_event, _write_surface

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.plugins.transforms.llm.templates import PromptTemplate
from elspeth.web.composer.tools.sessions import _validate_review_draft_content
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.validation import _validate_accepted_value_content


def _two_terms(left: str, right: str, *, repeat: bool = False) -> Call:
    name, arguments = deepcopy(VAGUE)
    patch = arguments["patch"]
    slot = patch["prompt_template_parts"][1]
    prefix = "Rate how cool (" + left
    middle = right + ") and how short ("
    tail = ") this row is: {{ row.text }}"
    patch["prompt_template"] = (DRAFT if repeat else "") + prefix + DRAFT + middle + "few words" + tail
    patch["prompt_template_parts"] = [
        *([slot] if repeat else []),
        {"kind": "text", "text": prefix},
        slot,
        {"kind": "text", "text": middle},
        {"kind": "interpretation_ref", "requirement_id": f"short:{NODE}"},
        {"kind": "text", "text": tail},
    ]
    patch["interpretation_requirements"].append({"kind": "vague_term", "user_term": "short", "draft": "few words"})
    return name, arguments


async def _accept_remaining_cards(harness: _Harness, client: AsyncClient) -> None:
    for _ in range(8):
        record = await harness.service.get_current_state(harness.session_id)
        async with acquire_compose_context(harness.service, harness.session_id) as context:
            await harness.app.state.interpretation_surfacing.surface_pending_interpretation_reviews(
                state_from_record(record),
                session_id=str(harness.session_id),
                current_state_id=str(record.id),
                only_missing_evidence=True,
                session_operation_context=context,
            )
        cards = await _open_cards(harness)
        if not cards:
            return
        card = cards[0]
        path = f"/api/sessions/{harness.session_id}/interpretations/{card['id']}"
        body = {"choice": "accepted_as_drafted"}
        if card["kind"] == "llm_prompt_template":
            shown = await client.get(f"{path}/prompt")
            assert shown.status_code == 200
            body["reviewed_anchor"] = shown.json()["anchor"]
        resolved = await client.post(f"{path}/resolve", json=body)
        assert resolved.status_code == 200, resolved.text
    pytest.fail("Reviews did not settle")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "left,answer,right,repeat",
    [
        ("", "{# only the title #}", "", False),
        ("", "50 {% of", "", False),
        ("{", "# only the title #}", "", False),
        ("", "{", "# only the title #}", False),
        ("{", "# only the title #}", "", True),
    ],
)
async def test_instruction_leaves_all_cards_and_head_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str, answer: str, right: str, repeat: bool
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, _two_terms(left, right, repeat=repeat))).status_code == 200
    pending = await _open_cards(harness)
    [card] = [item for item in pending if item["user_term"] == "cool"]
    before = await harness.service.get_current_state(harness.session_id)
    async with _client(harness) as client:
        reply = await client.post(
            f"/api/sessions/{harness.session_id}/interpretations/{card['id']}/resolve",
            json={"choice": "amended", "amended_value": answer},
        )
    assert reply.status_code == 422, reply.text
    detail = reply.json()["detail"]
    assert detail["code"] == "interpretation_not_literal"
    assert answer not in detail["message"]
    if len(answer) > 1:
        assert answer not in reply.text
    assert {c["id"] for c in await _open_cards(harness)} == {c["id"] for c in pending}
    assert (await harness.service.get_current_state(harness.session_id)).id == before.id


@pytest.mark.asyncio
async def test_adjacent_term_is_checked_against_the_answer_already_on_the_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _session(tmp_path, monkeypatch)
    name, arguments = _two_terms("", "")
    patch = arguments["patch"]
    middle = patch["prompt_template_parts"].pop(2)
    patch["prompt_template"] = patch["prompt_template"].replace(middle["text"], "")
    assert (await _message(harness, (name, arguments))).status_code == 200
    cards = {card["user_term"]: card["id"] for card in await _open_cards(harness)}
    root = f"/api/sessions/{harness.session_id}/interpretations"
    async with _client(harness) as client:
        first = await client.post(f"{root}/{cards['cool']}/resolve", json={"choice": "amended", "amended_value": "title {"})
        assert first.status_code == 200, first.text
        before = await harness.service.get_current_state(harness.session_id)
        second = await client.post(f"{root}/{cards['short']}/resolve", json={"choice": "amended", "amended_value": "# words #}"})
        assert second.status_code == 422, second.text
        assert second.json()["detail"]["code"] == "interpretation_not_literal"
        assert (await harness.service.get_current_state(harness.session_id)).id == before.id
        assert cards["short"] in {card["id"] for card in await _open_cards(harness)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "left,answer,right",
    [
        ("", "100 % {sure}", ""),
        ("", "literal #} and %}", ""),
        ("{% raw %}", "{# only the title #}", "{% endraw %}"),
        ("  {#- note #}", "a #1 choice", ""),
    ],
)
async def test_words_reach_the_rendered_prompt_after_the_other_cards_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str, answer: str, right: str
) -> None:
    harness = await _session(tmp_path, monkeypatch)
    assert (await _message(harness, _two_terms(left, right))).status_code == 200
    [card] = [item for item in await _open_cards(harness) if item["user_term"] == "cool"]
    root = f"/api/sessions/{harness.session_id}"
    async with _client(harness) as client:
        reply = await client.post(f"{root}/interpretations/{card['id']}/resolve", json={"choice": "amended", "amended_value": answer})
        assert reply.status_code == 200, reply.text
        assert reply.json()["event"]["accepted_value"] == answer
        assert card["id"] not in {c["id"] for c in await _open_cards(harness)}
        await _accept_remaining_cards(harness, client)
        state = state_from_record(await harness.service.get_current_state(harness.session_id))
        prompt = next(node.options["prompt_template"] for node in state.nodes if node.id == NODE)
        assert (
            PromptTemplate(prompt).render({"text": "example"}) == f"Rate how cool ({answer}) and how short (few words) this row is: example"
        )
        assert (await client.get(f"{root}/state/yaml")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix,answer,suffix,as_drafted",
    [
        ("Rate {", "# title #}", "", False),
        ("Rate\r\n", "{", "# title #}", False),
        ("Rate ", "{# title #}", "", True),
        ("Rate {# ", "title #}", "", False),
        ("Rate {{ row.", "text", " }}", False),
        ("Rate {% raw %}", "{% endraw %}", "{% endraw %}", False),
    ],
)
async def test_inline_instruction_writes_nothing(test_client: TestClient, prefix: str, answer: str, suffix: str, as_drafted: bool) -> None:
    node = _llm_node()
    node["options"]["prompt_template"] = prefix + "{{interpretation:cool}}" + suffix
    seeded = await _seed_session_with_pending_event(test_client, node=node, llm_draft=answer if as_drafted else "ordinary")
    sid = seeded["session_id"]
    before = await _write_surface(test_client, sid)
    body = {"choice": "accepted_as_drafted"} if as_drafted else {"choice": "amended", "amended_value": answer}
    reply = await _post(test_client, f"/api/sessions/{sid}/interpretations/{seeded['event'].id}/resolve", json=body)
    assert reply.status_code == 422, reply.text
    assert reply.json()["detail"]["code"] == "interpretation_not_literal"
    assert answer not in reply.json()["detail"]["message"]
    assert await _write_surface(test_client, sid) == before


@pytest.mark.asyncio
async def test_inline_words_reach_the_prompt(test_client: TestClient) -> None:
    node = _llm_node()
    node["options"]["prompt_template"] = "Rate {{interpretation:cool}}"
    seeded = await _seed_session_with_pending_event(test_client, node=node)
    sid = seeded["session_id"]
    reply = await _post(
        test_client,
        f"/api/sessions/{sid}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended", "amended_value": "100 % {sure}"},
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["event"]["accepted_value"] == "100 % {sure}"
    assert await test_client.app.state.session_service.list_interpretation_events(sid, status="pending") == []
    state = state_from_record(await test_client.app.state.session_service.get_current_state(sid))
    assert PromptTemplate(state.nodes[0].options["prompt_template"]).render({}) == "Rate 100 % {sure}"


def test_non_template_draft_keeps_literal_punctuation() -> None:
    value = "literal {# title #}"
    _validate_review_draft_content(InterpretationKind.INVENTED_SOURCE, value)
    _validate_accepted_value_content(value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix,answer,suffix,rendered",
    [
        ("{{interpretation:what's cool}} and ", "nice", "", None),
        ("{{interpretation:cool?}} and ", "nice", "", None),
        ("Rate ", "nice", " and {{interpretation:what's cool}}", None),
        ("Rate ", "nice\n", "", "Rate nice"),
        ("Rate ", "nice ", "{%- if row.x %}a{% endif %}", "Rate nicea"),
        ("{% if row.x -%}", " nice", "{% endif %}", "nice"),
        ("Rate\r", "\nnice\r\n", "", "Rate\nnice"),
    ],
)
async def test_inline_keeps_open_neighbours_and_blank_edges(
    test_client: TestClient, prefix: str, answer: str, suffix: str, rendered: str | None
) -> None:
    node = _llm_node()
    node["options"]["prompt_template"] = prefix + "{{interpretation:cool}}" + suffix
    seeded = await _seed_session_with_pending_event(test_client, node=node)
    sid = seeded["session_id"]
    reply = await _post(
        test_client,
        f"/api/sessions/{sid}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended", "amended_value": answer},
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["event"]["accepted_value"] == answer
    state = state_from_record(await test_client.app.state.session_service.get_current_state(sid))
    prompt = state.nodes[0].options["prompt_template"]
    assert prompt == prefix + answer + suffix
    if rendered is not None:
        assert PromptTemplate(prompt).render({"x": True}) == rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix,answer,suffix,action",
    [
        ("{{interpretation:cool?}} and {{ row.", "nice", " }}", "prompt in Composer"),
        ("{{interpretation:", "nice", "}}", "prompt in Composer"),
        ("Rate {% if row.x ", "nice", "", "prompt in Composer"),
        ("Rate ", "nice {% if row.x ", "", "wording on the card"),
        ("Rate {", "# nice #} ", "", "wording on the card"),
        ("Rate ", " {# nice #}\n", "", "wording on the card"),
    ],
)
async def test_refusal_points_to_the_edit_that_can_help(
    test_client: TestClient, prefix: str, answer: str, suffix: str, action: str
) -> None:
    node = _llm_node()
    node["options"]["prompt_template"] = prefix + "{{interpretation:cool}}" + suffix
    seeded = await _seed_session_with_pending_event(test_client, node=node)
    sid = seeded["session_id"]
    before = await _write_surface(test_client, sid)
    reply = await _post(
        test_client,
        f"/api/sessions/{sid}/interpretations/{seeded['event'].id}/resolve",
        json={"choice": "amended", "amended_value": answer},
    )
    assert reply.status_code == 422, reply.text
    assert action in reply.json()["detail"]["message"]
    assert "nice" not in reply.text
    assert await _write_surface(test_client, sid) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["surfaced", "requested", "proposal"])
@pytest.mark.parametrize("draft", ["{# only the title #}", DRAFT])
async def test_automatic_choice_keeps_an_answerable_card_when_the_draft_cannot_be_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, draft: str
) -> None:
    harness = await _session(tmp_path, monkeypatch, "explicit_approve" if path == "proposal" else "auto_commit")
    await _stop_asking(harness)
    edit = deepcopy(VAGUE)
    patch = edit[1]["patch"]
    patch["prompt_template"] = patch["prompt_template"].replace(DRAFT, draft)
    patch["interpretation_requirements"][0]["draft"] = draft
    reply = await _message(harness, edit, ASK) if path == "requested" else await _message(harness, edit)
    assert reply.status_code == 200, reply.text
    if path == "proposal":
        proposal = await _only_pending_proposal(harness, "patch_node_options")
        accepted = await _accept(harness, proposal.id)
        assert accepted.status_code == 200, accepted.text
    cards = [card for card in await _open_cards(harness) if card["user_term"] == "cool"]
    automatic = [item for item in await _decided(harness) if item[1] == "vague_term"]
    if draft == DRAFT:
        assert automatic == [(NODE, "vague_term", draft)]
        assert not cards
        return
    assert not automatic
    [card] = cards
    assert card["llm_draft"] == draft
    async with _client(harness) as client:
        resolved = await client.post(
            f"/api/sessions/{harness.session_id}/interpretations/{card['id']}/resolve",
            json={"choice": "amended", "amended_value": "nice"},
        )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["event"]["accepted_value"] == "nice"
    assert card["id"] not in {item["id"] for item in await _open_cards(harness)}
    assert (await harness.service.get_composer_preferences(harness.session_id)).interpretation_review_disabled
