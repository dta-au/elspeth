"""The Advisor checkpoint reads only exact-text user content from its real producers."""

import json
from types import SimpleNamespace

import pytest

from elspeth.contracts.composer_provider_context import PrivateProviderContext
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer import provider_gateway
from tests.unit.web.composer import test_advisor_checkpoint as checkpoint_fixtures
from tests.unit.web.composer._advisor_request_builders import advisor_request

make_service = checkpoint_fixtures.make_service
simple_state = checkpoint_fixtures.simple_state


@pytest.mark.asyncio
async def test_filtered_abandonment_capture_still_reaches_the_advisor(make_service, simple_state, monkeypatch):
    from elspeth.web.composer import advisor_checkpoint
    from elspeth.web.composer.advisor_abandonment import build_abandonment_review
    from elspeth.web.composer.tools.sessions import ADVISOR_TRIGGER_CANNOT_COMPLETE
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

    catalog = create_catalog_service()
    review = build_abandonment_review(
        request="Review the source.",
        messages=(),
        state=simple_state,
        plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
        request_identity="filtered-advisor-review",
        request_scope=(None, None, "filtered-advisor-review"),
        registration_revision=0,
    )
    arguments = advisor_request(
        trigger=ADVISOR_TRIGGER_CANNOT_COMPLETE,
        problem_summary="Review the available source fields.",
        abandonment_context=review,
    )
    service = make_service(composer_advisor_model="anthropic/claude-sonnet-4-6")
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            model="advisor-test-model",
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "decision": "STOP_CONFIRMED",
                                "reason": "Required input is unavailable.",
                                "next_action": None,
                                "question": None,
                            }
                        ),
                        tool_calls=None,
                    )
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=1, total_tokens=11),
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    monkeypatch.setattr(
        advisor_checkpoint,
        "capture_provider_context",
        lambda **_kwargs: PrivateProviderContext(
            disposition="filtered",
            canonical="{}",
            reasons=("recognized_credential",),
        ),
    )

    await service._advisor_checkpoint._call_advisor_with_audit_body(arguments, recorder=None, structured_output=True)

    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["plain", "rerendered", "evidence", "projected-evidence"])
async def test_checkpoint_prepared_advisor_user_content_requires_exact_text(make_service, simple_state, monkeypatch, entry):
    from elspeth.contracts.composer_messages import ToolResultMessage, lower_for_provider
    from elspeth.web.composer import advisor_checkpoint
    from elspeth.web.composer.advisor_abandonment import build_abandonment_review
    from elspeth.web.composer.advisor_context import build_advisor_user_message
    from elspeth.web.composer.prompt_guard_rendering import json_content_parts
    from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT
    from elspeth.web.composer.tools.sessions import ADVISOR_TRIGGER_CANNOT_COMPLETE
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
    from tests.unit.web.composer.test_advisor_transcript import _transcript_with_history

    abandonment = entry in {"evidence", "projected-evidence"}
    service = make_service(composer_advisor_model="anthropic/claude-sonnet-4-6" if abandonment else "openai/o3")
    review = None
    evidence_texts = []
    if abandonment:
        catalog = create_catalog_service()
        transcript = []
        if entry == "projected-evidence":
            schema = PLUGIN_SCHEMA_RESPONSE_CONTRACT.admit(catalog.get_schema("source", "csv")).to_wire()
            content = json.dumps({"success": True, "validation": {}, "affected_nodes": [], "version": 1, "data": schema})
            transcript.append(
                ToolResultMessage(
                    "schema", content, json_content_parts(content), ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED)
                )
            )
        review = build_abandonment_review(
            request="Review the source.",
            messages=transcript,
            state=simple_state,
            plugin_snapshot=PluginAvailabilitySnapshot.for_trained_operator(catalog),
            request_identity="advisor-review",
            request_scope=(None, None, "advisor-review"),
            registration_revision=0,
        )
        assert (review.delivery_records is not None) == (entry == "projected-evidence")
        selected = review.records if review.delivery_records is None else review.delivery_records
        evidence_texts = [record.provider_message().content for record in selected]
        assert evidence_texts and all(type(content) is str for content in evidence_texts)
    arguments = advisor_request(
        trigger=ADVISOR_TRIGGER_CANNOT_COMPLETE if abandonment else "proactive_security_safety",
        problem_summary="Review the available source fields.",
        abandonment_context=review,
        advisor_transcript=_transcript_with_history() if entry == "rerendered" else None,
    )
    initial_text = build_advisor_user_message(arguments)
    assert type(initial_text) is str

    calls = []

    async def capture(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            model="advisor-test-model",
            choices=[SimpleNamespace(message=SimpleNamespace(content="Inspect the source.", tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=1, total_tokens=11),
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", capture)

    async def prepare():
        return await service._advisor_checkpoint._call_advisor_with_audit_body(
            arguments, recorder=None, structured_output=abandonment, leave_out_all_earlier=entry == "rerendered"
        )

    await prepare()
    (call,) = calls
    system, main, *evidence = call["messages"]
    guard = call["prompt_guard_evidence"]
    assert guard.for_transport(call["messages"]) == call["messages"]
    assert guard.trusted_message_indexes == frozenset({0})
    for row, parts in zip(call["messages"][1:], guard.content_parts[1:], strict=True):
        assert parts is not None and "".join(part.text for part in parts) == row["content"]
    assert system["role"] == "system" and type(system["content"]) is (list if abandonment else str)
    assert main["role"] == "user" and type(main["content"]) is str
    if entry == "rerendered":
        assert "First requirement" in initial_text and "First requirement" not in main["content"]
        assert "Checking the state" in main["content"]
    else:
        assert main["content"] == initial_text
    assert [row["content"] for row in evidence] == evidence_texts
    witnesses = call["prepared_advisor_content"]
    assert [(item.message_index, item.content) for item in witnesses] == list(enumerate([main["content"], *evidence_texts], start=1))
    assert all(row["role"] == "user" and type(row["content"]) is str for row in evidence)
    assert all(type(item.content) is str for item in witnesses)

    def with_non_text_user_content(messages):
        detached = lower_for_provider(messages)
        # Inject after partition validation so the checkpoint reader sees the value.
        if detached.messages[-1]["role"] == "user":
            detached.messages[-1]["content"] = [{"type": "text", "text": "A structured text block."}]
        return detached

    monkeypatch.setattr(advisor_checkpoint, "lower_for_provider", with_non_text_user_content)
    with pytest.raises(AuditIntegrityError, match="Advisor user message lacks its complete text"):
        await prepare()
    assert len(calls) == 1
