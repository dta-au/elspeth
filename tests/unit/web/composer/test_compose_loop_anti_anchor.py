"""Integration test for §7.7 anti-anchor hint injection through the real
``ComposerServiceImpl._compose_loop``.

Unit tests in ``test_anti_anchor.py`` exercise the trigger logic in isolation;
this test exercises the wiring — that the loop calls ``record_failure`` at
each failure site, ``record_success`` on each success path, and injects the
hint into ``llm_messages`` BEFORE the next LLM call (not after, where the LLM
would never see it).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode
from elspeth.contracts.composer_messages import UserMessage, lower_for_provider
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMCompletion
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner
from elspeth.web.composer.control_messages import anti_anchor_control_envelope, replay_composer_control_message
from elspeth.web.composer.planning_application import _freeform_planner_conversation_context
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.service import (
    ComposerAvailability,
    ComposerServiceImpl,
)
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.config import WebSettings
from elspeth.web.sessions.routes._helpers import _composer_chat_history
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.tool_calls import answering
from tests.unit.web.composer._helpers import _composer_service_with_session

from .conftest import build_test_sessions_service


@dataclass
class _FakeFunction:
    name: str
    arguments: str


@dataclass
class _FakeToolCall:
    id: str
    function: _FakeFunction


@dataclass
class _FakeMessage:
    content: str | None
    tool_calls: list[_FakeToolCall] | None


@dataclass
class _FakeChoice:
    message: _FakeMessage


@dataclass
class _FakeLLMResponse:
    choices: list[_FakeChoice]


@dataclass
class _ScriptedCompletion:
    turns: list[_AdmittedLLMCompletion]
    messages: list[list[dict[str, Any]]] = field(default_factory=list)

    async def respond(self, messages: list[dict[str, Any]], *_args: object, **_kwargs: object) -> _AdmittedLLMCompletion:
        self.messages.append(deepcopy(messages))
        assert len(self.messages) <= len(self.turns), "the provider exceeded the finite scripted call sequence"
        return self.turns[len(self.messages) - 1]


@contextmanager
def _review_terminal_reply(service: ComposerServiceImpl, expected_reply: str):
    """Keep real END ownership; supply one SDK verdict for this exact diagnostic reply."""
    assert service._advisor_checkpoint._run_advisor_checkpoint.__func__ is AdvisorCheckpointOwner._run_advisor_checkpoint
    reviews = []

    async def complete(**kwargs):
        assert kwargs["model"] == service._settings.composer_advisor_model
        assert kwargs.get("tools") is None
        assert "response_format" in kwargs
        assert not reviews, "Only one terminal END response is supplied"
        from tests.helpers.advisor_review import parse_advisor_publication_review

        review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
        assert review["current_request"] == "Build something"
        assert review["candidate_reply"] == expected_reply
        reviews.append(review)
        return litellm.ModelResponse(
            model=kwargs["model"],
            id="anti-anchor-terminal-review",
            choices=[
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "verdict": "CLEAN",
                                "category": "other",
                                "steps": [],
                                "findings": "",
                                "note": None,
                                "publication_verdict": "ADMIT",
                            }
                        ),
                    },
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 20},
        )

    with patch("litellm.acompletion", side_effect=complete):
        yield reviews
    assert len(reviews) == 1


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _mock_catalog() -> MagicMock:
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(
            name="csv",
            description="CSV source",
            plugin_type="source",
            config_fields=[],
        ),
    ]
    catalog.list_transforms.return_value = []
    catalog.list_sinks.return_value = []
    catalog.get_schema.return_value = PluginSchemaInfo(
        name="csv",
        plugin_type="source",
        description="CSV source",
        json_schema={"title": "Config", "properties": {}},
        knob_schema={"fields": []},
    )
    return catalog


def _make_settings() -> WebSettings:
    return WebSettings(
        data_dir=Path("/data"),
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        composer_prompt_guard_mode="debug-when-unconfigured",
        shareable_link_signing_key=b"\x00" * 32,
    )


def _make_response_with_tool(tool_id: str, tool_name: str, args: dict[str, Any]) -> _AdmittedLLMCompletion:
    return _admit_composer_llm_completion(
        _FakeLLMResponse(
            choices=[
                _FakeChoice(
                    message=_FakeMessage(
                        content=None,
                        tool_calls=[
                            _FakeToolCall(
                                id=tool_id,
                                function=_FakeFunction(name=tool_name, arguments=json.dumps(args)),
                            )
                        ],
                    )
                )
            ]
        )
    )


def _make_text_only_response(content: str) -> _AdmittedLLMCompletion:
    return _admit_composer_llm_completion(_FakeLLMResponse(choices=[_FakeChoice(message=_FakeMessage(content=content, tool_calls=None))]))


@pytest.fixture(autouse=True)
def _composer_available_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    def _available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="test")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


@pytest.mark.asyncio
@pytest.mark.parametrize("different_errors", [False, True])
async def test_three_identical_arg_error_failures_inject_hint_before_fourth_turn(different_errors: bool) -> None:
    """The hint must reach the model BEFORE the next LLM call, not after.

    Drive 3 turns where the LLM issues the same set_metadata call with the
    same arguments and execute_tool raises ToolArgumentError each time. On
    turn 4 the LLM produces a text-only response, reviewed by real END. Inspect the
    dispatch snapshot on turn 4: the hint must appear after the third tool
    result, before termination.
    """
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()

    identical_args = {"patch": {"name": "Anchored Build"}}

    def turn_with_failure(call_id: str) -> _AdmittedLLMCompletion:
        return _make_response_with_tool(call_id, "set_metadata", identical_args)

    turns = [
        turn_with_failure("call_1"),
        turn_with_failure("call_2"),
        turn_with_failure("call_3"),
        _make_text_only_response("I give up."),
    ]
    scripted = _ScriptedCompletion(turns)

    categories = (SchemaViolationCode.MISSING, SchemaViolationCode.INVALID_TYPE, SchemaViolationCode.OUT_OF_BOUNDS)
    errors = [
        ToolArgumentError(
            code="semantic_rule",
            argument="patch",
            expected="non-anchored payload",
            actual_type="dict",
            schema_violations=(SchemaViolation(loc=("patch",), code=code),),
        )
        for code in (categories if different_errors else (categories[0],) * 3)
    ]
    events = []

    async def capture_progress(event):
        events.append(event)

    with (
        _review_terminal_reply(service, "I give up."),
        patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=errors,
        ),
    ):
        mock_llm.side_effect = scripted.respond
        result = await service.compose("Build something", [], state, session_id=session_id, progress=capture_progress)

    # The fourth LLM call is the post-hint LLM call. Inspect its messages
    # argument and find the system-injected hint.
    assert mock_llm.call_count == 4, f"expected 4 PRIMARY calls (3 mutating + prose), got {mock_llm.call_count}"
    assert result.repair_turns_used == 0
    fourth_call_messages = scripted.messages[3]

    hint_messages = [
        m
        for m in fourth_call_messages
        if isinstance(m, dict) and m.get("role") == "user" and "[ELSPETH-SYSTEM-HINT]" in str(m.get("content", ""))
    ]
    assert len(hint_messages) == 1, (
        f"expected exactly one [ELSPETH-SYSTEM-HINT] in fourth-turn messages; got {len(hint_messages)} "
        f"(messages: {[(m.get('role'), str(m.get('content', ''))[:60]) for m in fourth_call_messages]})"
    )
    hint_text = hint_messages[0]["content"]
    assert "set_metadata" in hint_text, "hint should name the anchored tool"
    assert "byte-identical" in hint_text or "identical" in hint_text
    assert "same error" not in hint_text
    assert "will keep failing" not in hint_text
    retry_event = next(event for event in events if event.headline == "ELSPETH observed three failed calls to the same tool.")
    assert retry_event.evidence[0] == "The last 3 tool calls used identical arguments and failed."
    reported = [json.loads(invocation.result_canonical)["validation_errors"][0]["type"] for invocation in result.tool_invocations]
    assert reported == [code.value for code in (categories if different_errors else (categories[0],) * 3)]


@pytest.mark.asyncio
async def test_anti_anchor_hint_is_durable_before_fourth_call_and_replays_once(tmp_path: Path) -> None:
    """The provider-visible hint must be committed before the call it changes."""
    catalog = _mock_catalog()
    sessions = build_test_sessions_service(data_dir=tmp_path)
    with sessions._engine.begin() as conn:
        ensure_test_identity(conn, identity_id="anti-anchor-user")
        grant_test_pipeline_user(conn, identity_id="anti-anchor-user")
    session = await sessions.create_session("anti-anchor-user", "Anti-anchor audit", "local")
    service = ComposerServiceImpl.for_trained_operator(
        catalog=catalog,
        settings=_make_settings(),
        sessions_service=sessions,
    )
    state = _empty_state()
    identical_args = {"patch": {"name": "Anchored Build"}}
    arg_error = ToolArgumentError(argument="patch", expected="non-anchored payload", actual_type="dict", code="semantic_rule")
    call_count = 0

    async def respond(messages: list[dict[str, Any]], *_args: object, **_kwargs: object) -> _AdmittedLLMCompletion:
        nonlocal call_count
        call_count += 1
        assert call_count <= 4, "the provider exceeded the three failures and prose script"
        if call_count <= 3:
            return _make_response_with_tool(f"call_{call_count}", "set_metadata", identical_args)

        # The durable write is a precondition of the provider call, not
        # best-effort settlement after the model has already observed it.
        stored = await sessions.get_messages(session.id, limit=None)
        durable_hints = [message for message in stored if message.role == "audit" and "[ELSPETH-SYSTEM-HINT]" in message.content]
        assert len(durable_hints) == 1
        durable = durable_hints[0]
        assert durable.writer_principal == "compose_loop"
        assert durable.tool_calls == (
            {
                "_kind": "composer_control_message",
                "schema": "composer.control-message.v2",
                "origin": "anti_anchor",
                "provider_role": "user",
                "content_hash": stable_hash(
                    {
                        "_kind": "composer_control_message",
                        "schema": "composer.control-message.v2",
                        "origin": "anti_anchor",
                        "provider_role": "user",
                        "content": durable.content,
                    }
                ),
            },
        )

        # A fresh service/route reconstruction must recover the same provider
        # role and exact redacted content without duplicating the intervention.
        replayed = _composer_chat_history(stored)
        replayed_hints = [
            message for message in replayed if isinstance(message, UserMessage) and "[ELSPETH-SYSTEM-HINT]" in message.content
        ]
        assert replayed_hints == [UserMessage(durable.content)]
        assert messages.count(lower_for_provider(replayed_hints).messages[0]) == 1
        return _make_text_only_response("The durable hint changed my next action.")

    with (
        _review_terminal_reply(service, "The durable hint changed my next action."),
        patch.object(service._provider_gateway, "_call_llm", side_effect=respond),
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=[arg_error, arg_error, arg_error],
        ),
    ):
        result = await service.compose("Build something", [], state, session_id=str(session.id))

    assert call_count == 4
    assert result.repair_turns_used == 0


@pytest.mark.asyncio
async def test_replayed_anti_anchor_user_role_is_not_misattributed_to_the_human(tmp_path: Path) -> None:
    sessions = build_test_sessions_service(data_dir=tmp_path)
    with sessions._engine.begin() as conn:
        ensure_test_identity(conn, identity_id="anti-anchor-user")
        grant_test_pipeline_user(conn, identity_id="anti-anchor-user")
    session = await sessions.create_session("anti-anchor-user", "History custody", "local")
    await sessions.add_message(
        session.id,
        "user",
        "Route rows with amount > 500 to high_value.",
        writer_principal="route_user_message",
    )
    control_content = "[ELSPETH-SYSTEM-HINT] Choose a structurally different repair."
    await sessions.add_message(
        session.id,
        "audit",
        control_content,
        tool_calls=[anti_anchor_control_envelope(control_content)],
        writer_principal="compose_loop",
    )

    replayed = _composer_chat_history(await sessions.get_messages(session.id, limit=None))
    context = _freeform_planner_conversation_context("Build the requested pipeline.", replayed)

    assert context is not None
    assert [request.content for request in context.prior_user_requests] == ["Route rows with amount > 500 to high_value."]


@pytest.mark.parametrize("tamper", ("content", "stored_role", "writer_principal", "provider_role", "origin"))
def test_anti_anchor_control_replay_fails_closed_on_provenance_tamper(tamper: str) -> None:
    content = "[ELSPETH-SYSTEM-HINT] Choose a structurally different repair."
    envelope = anti_anchor_control_envelope(content)
    stored_role = "audit"
    writer_principal = "compose_loop"
    if tamper == "content":
        content += " altered"
    elif tamper == "stored_role":
        stored_role = "user"
    elif tamper == "writer_principal":
        writer_principal = "route_user_message"
    elif tamper == "provider_role":
        envelope["provider_role"] = "system"
    else:
        envelope["origin"] = "not_a_registered_origin"

    with pytest.raises(AuditIntegrityError):
        replay_composer_control_message(
            stored_role=stored_role,
            writer_principal=writer_principal,
            content=content,
            tool_calls=[envelope],
        )


@pytest.mark.asyncio
async def test_identical_failure_hint_does_not_solicit_canary_into_assistant_prose() -> None:
    """The synthetic hint must not cause failed argument values to become durable prose."""
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()
    canary = "anti-anchor-sensitive-canary"
    identical_args = {"patch": {"name": canary}}
    call_count = 0
    dispatched_messages: list[list[dict[str, Any]]] = []

    async def respond(messages: list[dict[str, Any]], *_args: object, **_kwargs: object) -> _AdmittedLLMCompletion:
        nonlocal call_count
        call_count += 1
        dispatched_messages.append(deepcopy(messages))
        assert call_count <= 4, "the provider exceeded the three failures and prose script"
        if call_count <= 3:
            return _make_response_with_tool(f"call_{call_count}", "set_metadata", identical_args)
        hint = next(
            str(message["content"])
            for message in messages
            if message.get("role") == "user" and "[ELSPETH-SYSTEM-HINT]" in str(message.get("content", ""))
        )
        if "do not repeat" not in hint.lower() or "literal values" not in hint.lower():
            return _make_text_only_response(f"The prior value was {canary}.")
        return _make_text_only_response("The validator named patch.name; the structural mismatch is its expected shape.")

    mock_llm = AsyncMock(spec=service._provider_gateway._call_llm, side_effect=respond)
    arg_error = ToolArgumentError(argument="patch", expected="non-anchored payload", actual_type="dict", code="semantic_rule")
    with (
        _review_terminal_reply(service, "The validator named patch.name; the structural mismatch is its expected shape."),
        patch.object(service._provider_gateway, "_call_llm", mock_llm),
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=[arg_error, arg_error, arg_error],
        ),
    ):
        result = await service.compose("Build something", [], state, session_id=session_id)

    assert mock_llm.call_count == 4
    assert result.repair_turns_used == 0
    fourth_call_messages = dispatched_messages[3]
    hint_text = next(
        str(message["content"])
        for message in fourth_call_messages
        if isinstance(message, dict) and message.get("role") == "user" and "[ELSPETH-SYSTEM-HINT]" in str(message.get("content", ""))
    )
    assert canary not in hint_text
    assert canary not in result.message
    assert result.raw_assistant_content is None or canary not in result.raw_assistant_content


@pytest.mark.asyncio
async def test_three_distinct_arg_error_failures_inject_drift_hint_before_fourth_turn() -> None:
    """Same-tool failed payload drift must also reach the model before surrender."""
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()

    turns = [
        _make_response_with_tool("call_1", "set_metadata", {"patch": {"name": "Draft A"}}),
        _make_response_with_tool("call_2", "set_metadata", {"patch": {"name": "Draft B"}}),
        _make_response_with_tool("call_3", "set_metadata", {"patch": {"name": "Draft C"}}),
        _make_text_only_response("I am stuck."),
    ]
    scripted = _ScriptedCompletion(turns)

    arg_error = ToolArgumentError(argument="patch", expected="valid metadata patch", actual_type="dict", code="semantic_rule")

    with (
        _review_terminal_reply(service, "I am stuck."),
        patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=[arg_error, arg_error, arg_error],
        ),
    ):
        mock_llm.side_effect = scripted.respond
        result = await service.compose("Build something", [], state, session_id=session_id)

    assert mock_llm.call_count == 4
    assert result.repair_turns_used == 0
    fourth_call_messages = scripted.messages[3]
    hint_messages = [
        m
        for m in fourth_call_messages
        if isinstance(m, dict) and m.get("role") == "user" and "[ELSPETH-SYSTEM-HINT]" in str(m.get("content", ""))
    ]
    assert len(hint_messages) == 1
    hint_text = hint_messages[0]["content"]
    assert "set_metadata" in hint_text
    assert "error details and validation changes were not compared" in hint_text
    assert "different arguments" in hint_text


@pytest.mark.asyncio
async def test_discovery_success_between_mutation_failures_does_not_break_anchor() -> None:
    """Regression test for the smoke-session bug discovered 2026-05-06.

    The Tier 1 RED's failure pattern interleaves discovery tool calls
    (`get_plugin_schema`, `get_pipeline_state`) between mutation retries.
    Discovery successes are observations, not progress — they must NOT
    clear the anti-anchor tracker. Without this guard, the threshold of 3
    consecutive identical mutation failures is never reached because each
    discovery call between retries clears the deque.

    This test drives:
      turn 1: set_pipeline #1   (fails)
      turn 2: get_plugin_schema (succeeds — discovery, must not clear)
      turn 3: set_pipeline #2   (fails, identical args)
      turn 4: get_plugin_schema (succeeds — discovery, must not clear)
      turn 5: set_pipeline #3   (fails, identical args)
      turn 6: text-only         (real END reviews this terminal diagnostic)

    Asserts that turn 6's LLM call sees the [ELSPETH-SYSTEM-HINT].
    """
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()

    identical_args = {"patch": {"name": "Anchored Across Discoveries"}}
    discovery_args = {"name": "csv", "plugin_type": "source"}
    turns = [
        _make_response_with_tool("c1", "set_metadata", identical_args),
        _make_response_with_tool("d1", "get_plugin_schema", discovery_args),
        _make_response_with_tool("c2", "set_metadata", identical_args),
        _make_response_with_tool("d2", "get_plugin_schema", discovery_args),
        _make_response_with_tool("c3", "set_metadata", identical_args),
        _make_text_only_response("Either the hint will help me or I give up."),
    ]
    scripted = _ScriptedCompletion(turns)

    arg_error = ToolArgumentError(argument="patch", expected="x", actual_type="dict", code="semantic_rule")

    # Keep the real schema producer and selected response admission. Only
    # mutation failures are injected; a successful discovery without its
    # owned schema data would be producer corruption, not this control.
    from elspeth.web.composer.tools import ToolResult
    from tests.helpers.tool_calls import execute_tool

    def dispatch_with_mutation_failures(tool_name: str, *args: Any, **kwargs: Any) -> ToolResult:
        if tool_name == "set_metadata":
            raise arg_error
        return execute_tool(tool_name, *args, **kwargs)

    # `get_plugin_schema` is cacheable — turn d2's identical args hit the
    # discovery cache and bypass execute_tool entirely. So execute_tool is
    # called only 4 times (c1, d1, c2, c3); d2 is served from cache. The
    # bug-under-test is whether the cache-hit-discovery still counts as a
    # mutation success that clears the tracker. (It must not — cache-hit
    # path was already gated above; this test verifies the dispatch path
    # gate too.)
    with (
        _review_terminal_reply(service, "Either the hint will help me or I give up."),
        patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
        patch("elspeth.web.composer.tool_batch.execute_tool", side_effect=dispatch_with_mutation_failures) as mock_execute,
    ):
        mock_llm.side_effect = scripted.respond
        result = await service.compose("Build something", [], state, session_id=session_id)

    # 6th LLM call should see the hint after the 3rd identical mutation failure.
    assert mock_llm.call_count == 6, f"expected 6 PRIMARY calls through the post-hint diagnostic, got {mock_llm.call_count}"
    assert result.repair_turns_used == 0
    assert [call.args[0] for call in mock_execute.call_args_list] == [
        "set_metadata",
        "get_plugin_schema",
        "set_metadata",
        "set_metadata",
    ]
    sixth_call_messages = scripted.messages[5]
    discoveries = [message for message in sixth_call_messages if message.get("tool_call_id") in {"d1", "d2"}]
    assert [message["tool_call_id"] for message in discoveries] == ["d1", "d2"]
    assert all(json.loads(message["content"])["success"] for message in discoveries)
    assert json.loads(discoveries[0]["content"])["data"] == json.loads(discoveries[1]["content"])["data"]
    hint_messages = [m for m in sixth_call_messages if isinstance(m, dict) and "[ELSPETH-SYSTEM-HINT]" in str(m.get("content", ""))]
    assert len(hint_messages) == 1, (
        f"expected 1 hint after 3 identical mutation failures interleaved with discovery successes; got {len(hint_messages)}"
    )


@pytest.mark.asyncio
async def test_mutation_success_breaks_anchor() -> None:
    """A successful mutation between failures must clear the tracker.

    Verifies the inverse of the discovery test: a *mutation* success (not a
    discovery success) does break the anchor, because it represents real
    progress. After: 2 fails -> 1 mutation-success -> 2 fails -> text. The
    hint must NOT fire (only 2 consecutive failures post-success).
    """
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()

    args = {"patch": {"name": "Two-Then-Reset"}}
    turns = [
        _make_response_with_tool("c1", "set_metadata", args),
        _make_response_with_tool("c2", "set_metadata", args),
        _make_response_with_tool("c3", "set_metadata", args),  # this one succeeds
        _make_response_with_tool("c4", "set_metadata", args),
        _make_response_with_tool("c5", "set_metadata", args),
        _make_text_only_response("Below threshold post-reset."),
    ]
    scripted = _ScriptedCompletion(turns)

    arg_error = ToolArgumentError(argument="patch", expected="x", actual_type="dict", code="semantic_rule")

    from dataclasses import replace as dc_replace

    from elspeth.web.composer.state import ValidationSummary
    from elspeth.web.composer.tools import ToolResult

    mutation_success = ToolResult(
        success=True,
        updated_state=dc_replace(state, version=state.version + 1),
        validation=ValidationSummary(
            is_valid=True,
            errors=(),
            warnings=(),
            suggestions=(),
            semantic_contracts=(),
        ),
        affected_nodes=(),
    )

    with (
        _review_terminal_reply(service, "Below threshold post-reset."),
        patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=answering(arg_error, arg_error, mutation_success, arg_error, arg_error),
        ),
    ):
        mock_llm.side_effect = scripted.respond
        result = await service.compose("Build something", [], state, session_id=session_id)

    assert mock_llm.call_count == 6
    assert result.repair_turns_used == 0
    sixth_call_messages = scripted.messages[5]
    hint_messages = [m for m in sixth_call_messages if isinstance(m, dict) and "[ELSPETH-SYSTEM-HINT]" in str(m.get("content", ""))]
    assert hint_messages == [], (
        "mutation success between failure pairs must reset the tracker — two post-success failures alone are below threshold"
    )


@pytest.mark.asyncio
async def test_two_identical_failures_do_not_inject_hint() -> None:
    """Below threshold (N=3) the hint must not fire."""
    catalog = _mock_catalog()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=_make_settings())
    state = _empty_state()

    args = {"patch": {"name": "Two Strikes"}}
    turns = [
        _make_response_with_tool("c1", "set_metadata", args),
        _make_response_with_tool("c2", "set_metadata", args),
        _make_text_only_response("not stuck yet"),
    ]
    scripted = _ScriptedCompletion(turns)
    arg_error = ToolArgumentError(argument="patch", expected="x", actual_type="dict", code="semantic_rule")

    with (
        _review_terminal_reply(service, "not stuck yet"),
        patch.object(service._provider_gateway, "_call_llm", new_callable=AsyncMock) as mock_llm,
        patch(
            "elspeth.web.composer.tool_batch.execute_tool",
            side_effect=[arg_error, arg_error],
        ),
    ):
        mock_llm.side_effect = scripted.respond
        result = await service.compose("Build something", [], state, session_id=session_id)

    assert mock_llm.call_count == 3
    assert result.repair_turns_used == 0
    # Inspect the THIRD and terminal PRIMARY call — no hint.
    third_call_messages = scripted.messages[2]
    hint_messages = [m for m in third_call_messages if isinstance(m, dict) and "[ELSPETH-SYSTEM-HINT]" in str(m.get("content", ""))]
    assert hint_messages == [], "hint must not fire below the 3-failure threshold"


@pytest.mark.asyncio
async def test_a_valid_change_beside_an_advisor_call_that_gives_up_is_refused_and_not_counted() -> None:
    """The change itself is right. Its place in the answer is refused, so that three such answers bring no hint."""
    service, session_id = _composer_service_with_session(catalog=_mock_catalog(), settings=_make_settings())
    state = _empty_state()
    gives_up = {"trigger": "cannot_complete", "problem_summary": "No input.", "recent_errors": [], "attempted_actions": []}

    def answer(number: int) -> _AdmittedLLMCompletion:
        calls = [(f"change_{number}", "set_metadata", {"patch": {"name": "Right"}}), (f"advice_{number}", "request_advisor_hint", gives_up)]
        message = _FakeMessage(
            None, [_FakeToolCall(id=call_id, function=_FakeFunction(name, json.dumps(sent))) for call_id, name, sent in calls]
        )
        return _admit_composer_llm_completion(_FakeLLMResponse([_FakeChoice(message)]))

    scripted = _ScriptedCompletion([answer(1), answer(2), answer(3), _make_text_only_response("I give up.")])
    with (
        _review_terminal_reply(service, "I give up."),
        patch.object(service._provider_gateway, "_call_llm", new=scripted.respond),
        patch("elspeth.web.composer.tool_batch.execute_tool") as executed,
    ):
        result = await service.compose("Build something", [], state, session_id=session_id)

    executed.assert_not_called()
    assert result.state == state and len(result.tool_invocations) == 6
    answers = [json.loads(message["content"]) for message in scripted.messages[3] if message["role"] == "tool"]
    assert [(body["success"], body["error_code"]) for body in answers] == [(False, "model_validation")] * 6
    assert all("cannot_complete must be the only tool call in its batch" in body["error"] for body in answers)
    assert not any("[ELSPETH-SYSTEM-HINT]" in str(message["content"]) for message in scripted.messages[3])
