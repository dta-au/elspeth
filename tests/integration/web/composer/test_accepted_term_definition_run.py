"""The run uses the definition approved on the latest term card."""

import csv
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution.errors import UnresolvedInterpretationPlaceholderError
from elspeth.web.execution.service import acquire_execute_lease
from elspeth.web.interpretation_state import approved_prompt_artifact_hash_from_options
from elspeth.web.secrets.service import ScopedSecretResolver
from tests.helpers.damaged_run_records import wait_until_closed
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.integration.web.composer import test_interpretation_run_backstop as backstop
from tests.integration.web.composer.test_interpretation_runtime_handoff import _make_fake_openai_response
from tests.integration.web.composer.test_prompt_review_card_end_to_end import _accept_as_drafted
from tests.unit.web.sessions.routes.composer.test_decision_cards_follow_the_draft import _decide, _whole_pipeline, _write
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import _harness, _pending_cards

engine = backstop.engine
secret_resolver = backstop.secret_resolver
execution_fixture = backstop.execution_fixture

_FIRST = "Popular and modern."
_SECOND = "Below 10 degrees Celsius."


def _source_and_output(state: CompositionState) -> CompositionState:
    source = state.sources["source"]
    schema = {"mode": "fixed", "fields": ["text: str"]}
    return replace(state, nodes=()).with_source(replace(source, options={**source.options, "schema": schema}))


def _step(definition: str) -> dict[str, Any]:
    return {
        "id": "ask",
        "node_type": "transform",
        "plugin": "llm",
        "input": "source_out",
        "on_success": "main",
        "on_error": "discard",
        "options": {
            "provider": "bedrock",
            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            "region_name": "us-east-1",
            "max_capacity_retry_seconds": 30,
            "schema": {"mode": "observed"},
            "required_input_fields": ["text"],
            "system_prompt": "Repeat the question.",
            "prompt_template": "Cool means {{interpretation:cool}} Is this cool? {{ row.text }}",
            "prompt_template_parts": [
                {"kind": "text", "text": "Cool means "},
                {"kind": "interpretation_ref", "requirement_id": "cool:ask"},
                {"kind": "text", "text": " Is this cool? {{ row.text }}"},
            ],
            "interpretation_requirements": [{"kind": "vague_term", "user_term": "cool", "draft": definition}],
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["requirements_only", "upsert_node", "repeated_prompt"])
async def test_run_waits_for_and_uses_the_new_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secret_resolver: ScopedSecretResolver,
    execution_fixture: ExecutionTestCustody,
    edit: str,
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_source_and_output, rows=b"text\nhello\n")
    sessions, session_id = harness.service, harness.session_id
    await _write(harness, _whole_pipeline(harness.seed_state, _step(_FIRST)))
    cards = await _pending_cards(harness)
    [original] = [card for card in cards if card.kind is InterpretationKind.VAGUE_TERM]
    assert original.llm_draft == _FIRST
    for card in cards:
        await _accept_as_drafted(sessions, session_id, card)
    assert await _pending_cards(harness) == []

    step = _step(_SECOND)
    if edit == "upsert_node":
        await _write(harness, ("upsert_node", step))
    else:
        options = step["options"]
        patch = {"interpretation_requirements": options["interpretation_requirements"]}
        if edit == "repeated_prompt":
            patch.update(prompt_template=options["prompt_template"], prompt_template_parts=options["prompt_template_parts"])
        await _write(harness, ("patch_node_options", {"node_id": "ask", "patch": patch}))

    [changed] = await _pending_cards(harness)
    assert changed.id != original.id
    assert (changed.kind, changed.user_term, changed.llm_draft) == (InterpretationKind.VAGUE_TERM, "cool", _SECOND)
    events = await sessions.list_interpretation_events(session_id, status="all")
    [first] = [event for event in events if event.id == original.id]
    assert (first.choice, first.accepted_value) == (InterpretationChoice.ACCEPTED_AS_DRAFTED, _FIRST)
    again = await _decide(harness, original.id)
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == "interpretation_already_resolved"

    sent: list[str] = []

    def repeat_question(*, messages: list[dict[str, Any]], model: str, **_kwargs: Any) -> Any:
        [question] = [message["content"] for message in messages if message["role"] == "user"]
        sent.append(question)
        return _make_fake_openai_response("Received " + question, model)

    monkeypatch.setattr("litellm.completion", repeat_question)
    (tmp_path / "payloads").mkdir(mode=0o700, exist_ok=True)
    service = backstop._build_execution_service(tmp_path, sessions, secret_resolver, execution_fixture)
    registry = service.execution_lease_release_registry
    try:
        _, blocked = await acquire_execute_lease(sessions, registry, session_id=session_id)
        async with blocked:
            with pytest.raises(UnresolvedInterpretationPlaceholderError) as refusal:
                await service.execute(session_id, session_operation_lease=blocked, user_id="alice", auth_provider_type="local")
        assert refusal.value.placeholders == (("ask", "cool"),)
        assert sent == []

        _, approved = await _accept_as_drafted(sessions, session_id, changed)
        assert await _pending_cards(harness) == []
        reviewed = approved.nodes[0].options
        assert reviewed["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash_from_options(reviewed)
        _, lease = await acquire_execute_lease(sessions, registry, session_id=session_id)
        try:
            run_id = await service.execute(session_id, session_operation_lease=lease, user_id="alice", auth_provider_type="local")
        except BaseException:
            await lease.close()
            raise
        assert await wait_until_closed(harness.app, str(run_id)) == "completed"
    finally:
        await execution_fixture.shutdown_service(service)

    expected = "Cool means Below 10 degrees Celsius. Is this cool? hello"
    assert expected in sent
    assert all(_FIRST not in prompt for prompt in sent)
    with (tmp_path / "outputs" / str(session_id) / "output.csv").open(encoding="utf-8", newline="") as output:
        [row] = csv.DictReader(output)
    assert row["llm_response"] == "Received " + expected
