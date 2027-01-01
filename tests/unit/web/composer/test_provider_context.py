"""Safe reconstructable logical request context with fake providers only."""

import ast
import asyncio
import inspect
import json
from copy import deepcopy
from dataclasses import replace

import litellm
import pytest

from elspeth.contracts.composer_messages import (
    AssistantMessage,
    AssistantTextBlocks,
    ComposerMessage,
    SystemMessage,
    ToolCallRecord,
    ToolResultMessage,
    UserMessage,
    lower_for_provider,
)
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import DetachedPromptGuardEvidence, PromptGuardContentPart, PromptGuardTrust
from elspeth.web.composer.audit import BufferingRecorder, llm_call_audit_envelope
from elspeth.web.composer.provider_context import capture_provider_context
from tests.fixtures.credential_samples import SYNTHETIC_OPENAI_KEY
from tests.unit.contracts.test_composer_llm_audit import _make_call
from tests.unit.web.composer._advisor_request_builders import advisor_request
from tests.unit.web.composer.test_private_evidence_persistence import private_writer as _private_writer

private_writer = _private_writer


def _messages(
    arguments: str = '{ "component": "summary" }', result: str = '{ "success": true }', tool_name: str = "get_pipeline_state"
) -> list[dict[str, object]]:
    return [
        {"role": "system", "content": [{"type": "text", "text": "Input data: ordinary text.", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "Inspect the current pipeline."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": tool_name, "arguments": arguments}}],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": result},
        {"role": "user", "content": "Transient validation feedback: inspect required input."},
    ]


def _field_mapper_arguments(mapping: dict[str, str]) -> str:
    return json.dumps(
        {
            "id": "n",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {"mapping": mapping, "schema": {"mode": "observed"}},
        }
    )


def _field_mapper_arguments_wire(mapping: str) -> str:
    return (
        '{"id":"n","node_type":"transform","plugin":"field_mapper","input":"rows",'
        '"on_success":"main","on_error":"discard","options":{"mapping":' + mapping + ',"schema":{"mode":"observed"}}}'
    )


def _tools() -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_pipeline_state",
                "description": "Read current state.",
                "strict": True,
                "parameters": {"type": "object", "properties": {"api_key": {"type": "string", "description": "Managed reference."}}},
            },
            "cache_control": {"type": "ephemeral"},
        }
    ]


def test_safe_context_preserves_order_markers_schema_vocabulary_and_original_json_strings() -> None:
    messages, tools = _messages(), _tools()
    expected = deepcopy((messages, tools))
    context = capture_provider_context(messages=messages, tools=tools)
    assert context.disposition == "retained"
    payload = json.loads(context.canonical)
    assert payload["messages"] == expected[0]
    assert payload["tools"] == expected[1]
    assert payload["schema_version"] == "composer.provider-context.v1"
    assert payload["capture_boundary"] == "prepared_litellm_messages_and_tools"
    messages[-1]["content"] = "Later mutation"
    tools.clear()
    assert json.loads(context.canonical)["messages"] == expected[0]
    assert json.loads(context.canonical)["tools"] == expected[1]


@pytest.mark.parametrize("tools", [None, []])
def test_tools_absence_and_empty_are_distinct(tools) -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": "hi"}], tools=tools)
    assert json.loads(context.canonical)["tools"] == tools


@pytest.mark.parametrize(
    ("arguments", "result", "tool_name"),
    [
        (_field_mapper_arguments({"password": "AKIAABCDEFGHIJKLMNOP"}), "{}", "upsert_node"),  # secret-scan: allow-this-line
        (
            _field_mapper_arguments_wire('{"pass\\u0077ord":"AKIAABCDEFGHIJKLMNOP"}'),  # secret-scan: allow-this-line
            "{}",
            "upsert_node",
        ),
        (_field_mapper_arguments({"note": "https://synthetic-user:synthetic-pass@example.invalid"}), "{}", "upsert_node"),
        ("{}", '{"api_key":"AKIAABCDEFGHIJKLMNOP"}', "get_pipeline_state"),  # secret-scan: allow-this-line
    ],
)
def test_recognized_material_filters_only_the_encoded_slot(arguments: str, result: str, tool_name: str) -> None:
    context = capture_provider_context(messages=_messages(arguments, result, tool_name), tools=_tools())
    assert context.disposition == "filtered"
    assert context.reasons == ("recognized_credential",)
    assert context.canonical is not None
    payload = json.loads(context.canonical)
    assert len(payload["messages"]) == len(_messages())
    assert payload["tools"] == _tools()
    assert "AKIAABCDEFGHIJKLMNOP" not in repr(context)  # secret-scan: allow-this-line


@pytest.mark.parametrize("name", ("password", "api_key", "token_count", "monkey_key"))
def test_ordinary_values_are_not_classified_by_mapping_name(name: str) -> None:
    arguments = _field_mapper_arguments({name: "synthetic-private-value"})
    context = capture_provider_context(messages=_messages(arguments, "{}", "upsert_node"), tools=_tools())
    assert context.disposition == "retained"
    assert json.loads(context.canonical)["messages"][2]["tool_calls"][0]["function"]["arguments"] == arguments


@pytest.mark.parametrize(
    "arguments,result,reason",
    [
        ('{"a":1,"a":2}', "{}", "duplicate_keys"),
        ('{"a":', "{}", "malformed_json"),
        ("{}", "not JSON", "malformed_json"),
        ('{"x":"data:image/png;base64,c3ludGhldGlj"}', "{}", "unsupported"),
    ],
)
def test_invalid_encoded_slots_remain_unavailable(arguments: str, result: str, reason: str) -> None:
    context = capture_provider_context(messages=_messages(arguments, result), tools=_tools())

    assert context.disposition == "unavailable"
    assert context.reasons == (reason,)
    assert context.canonical is None


@pytest.mark.parametrize("slot", ["default", "examples"])
def test_owned_tool_schema_values_are_not_scanned(slot: str) -> None:
    tools = _tools()
    tools[0]["function"]["parameters"]["properties"]["api_key"][slot] = "synthetic-private-value"
    context = capture_provider_context(messages=[{"role": "user", "content": "hi"}], tools=tools)
    assert context.disposition == "retained"
    assert json.loads(context.canonical)["tools"] == tools


@pytest.mark.parametrize(
    "message",
    [
        {"content": "missing role"},
        {"role": [], "content": "hi"},
        {"role": {}, "content": "hi"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}]},
        {"role": "user", "content": [{"text": "missing type"}]},
        {"role": "user", "content": "data:image/png;base64,c3ludGhldGlj"},
        {"role": "user", "content": "hi", "opaque_extension": "private"},
        {"role": "user", "content": "hi", "tool_call_id": "sk-synthetic-private-value-" + "a" * 24},
        {"role": "assistant", "content": "hi", "tool_call_id": "sk-synthetic-private-value-" + "a" * 24},
        {"role": "tool", "tool_call_id": "unknown", "content": "{}"},
    ],
)
def test_images_and_unknown_protocol_shapes_are_closed_unavailable(message) -> None:
    context = capture_provider_context(messages=[message], tools=None)
    assert context.disposition == "unavailable"
    assert context.canonical is None


@pytest.mark.parametrize("role", ["system", "developer", "user", "assistant"])
@pytest.mark.parametrize("value", ["ordinary-id", "sk-synthetic-private-value-" + "a" * 24, {"api_key": "opaque"}, [], None])
def test_inapplicable_tool_call_ids_are_never_retained(role, value) -> None:
    context = capture_provider_context(messages=[{"role": role, "content": "hello", "tool_call_id": value}], tools=None)
    assert context.disposition == "unavailable"
    assert context.canonical is None


def test_tool_definition_without_type_is_unavailable() -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": "hi"}], tools=[{"function": {"name": "list_sources"}}])
    assert context.disposition == "unavailable"
    assert context.reasons == ("unsupported",)


def test_recognized_credential_text_and_declared_plugin_slots_are_withheld() -> None:
    text = capture_provider_context(messages=[{"role": "user", "content": SYNTHETIC_OPENAI_KEY}], tools=None)
    assert text.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in text.canonical
    messages = _messages('{"plugin":"database","options":{"url":"postgresql://opaque-private-location"}}')
    messages[2]["tool_calls"][0]["function"]["name"] = "set_output"
    context = capture_provider_context(messages=messages, tools=None)
    assert context.disposition == "filtered"
    assert context.reasons == ("credential_field",)


def test_managed_reference_is_not_treated_as_a_literal_credential() -> None:
    arguments = json.dumps(
        {
            "id": "classifier",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "output",
            "on_error": "discard",
            "options": {"api_key": {"secret_ref": "managed_key"}},
        }
    )
    context = capture_provider_context(messages=_messages(arguments, tool_name="upsert_node"), tools=None)
    assert context.disposition == "retained"


@pytest.mark.parametrize("content", ["x" * 1_048_577, "☃" * 349_526])
def test_aggregate_string_bound_has_no_retained_prefix(content: str) -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": content}], tools=None)
    assert context.disposition == "unavailable"
    assert context.reasons == ("bounds",)


def test_aggregate_and_depth_bounds_apply_across_the_request() -> None:
    under = capture_provider_context(messages=[{"role": "user", "content": "☃" * 65_537}], tools=None)
    assert under.disposition == "retained"
    over = capture_provider_context(messages=[{"role": "user", "content": "x" * 60_000} for _ in range(18)], tools=None)
    assert over.reasons == ("bounds",)
    deep = []
    for _ in range(70):
        deep = [deep]
    assert capture_provider_context(messages=deep, tools=None).reasons == ("bounds",)
    assert capture_provider_context(messages=[None] * 10_001, tools=None).reasons == ("bounds",)


def test_hostile_objects_are_not_stringified() -> None:
    class Hostile:
        def __repr__(self):
            raise AssertionError("repr called")

        def __str__(self):
            raise AssertionError("str called")

    context = capture_provider_context(messages=[{"role": "user", "content": Hostile()}], tools=None)
    assert context.reasons == ("unsupported",)


@pytest.mark.parametrize("value,reason", [(2**60, "unsupported"), ("\ud800", "bounds")])
def test_noncanonical_scalar_values_are_closed_unavailable(value, reason) -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": value}], tools=None)
    assert context.disposition == "unavailable"
    assert context.canonical is None
    assert context.reasons == (reason,)


def test_numeric_canonical_domain_is_enforced_in_valid_schema_position() -> None:
    tools = _tools()
    tools[0]["function"]["parameters"]["properties"]["count"] = {"type": "integer", "default": 2**60}
    context = capture_provider_context(messages=[{"role": "user", "content": "hi"}], tools=tools)
    assert context.disposition == "unavailable"
    assert context.reasons == ("unsupported",)
    assert context.canonical is None


def test_encoded_slot_bounds_apply_after_decoding() -> None:
    # The encoded and decoded representations share the request budget.
    context = capture_provider_context(messages=_messages(json.dumps({"note": "x" * 600_000})), tools=None)
    assert context.disposition == "unavailable"
    assert context.reasons == ("bounds",)


def test_private_context_does_not_change_public_call_record_or_repr() -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": "PRIVATE CONTEXT CANARY"}], tools=None)
    original = _make_call()
    call = replace(original, private_request=context)
    assert call.to_dict() == original.to_dict()
    assert llm_call_audit_envelope(call) == llm_call_audit_envelope(original)
    assert "PRIVATE CONTEXT CANARY" not in repr((context, call))


@pytest.mark.asyncio
async def test_unavailable_context_persists_no_unsafe_content_or_digest(private_writer) -> None:
    from elspeth.web.composer.audit_storage import private_diagnostic_drafts
    from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence

    context = capture_provider_context(
        messages=[{"role": "user", "content": "hello", "tool_call_id": {"api_key": "synthetic-private-canary"}}], tools=None
    )
    call = replace(_make_call(), private_request=context)
    sessions, session, operation, _ = private_writer
    drafts = private_diagnostic_drafts(call, context=operation)
    await sessions.add_messages_atomic(
        session.id, drafts, writer_principal="compose_loop", session_operation_context=operation, audit_only=True
    )
    rows = await sessions.get_messages(session.id, limit=None)
    assert len(rows) == 1
    evidence = ComposerDiagnosticEvidence.from_envelope(rows[0].tool_calls[0], expected_session_id=str(session.id))
    assert evidence.arguments.disposition == "unavailable"
    assert evidence.arguments.content is None
    assert evidence.arguments.retained_sha256 is None
    assert "synthetic-private-canary" not in repr((call, context, evidence, rows))


@pytest.mark.asyncio
async def test_unsupported_filtered_context_persists_its_projected_content(private_writer) -> None:
    from elspeth.web.composer.audit_storage import private_diagnostic_drafts
    from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence

    context = capture_provider_context(
        messages=_messages('{"node_id":"node","patch":{},"outside":"not disclosed"}', tool_name="patch_node_options"),
        tools=None,
    )
    assert context.disposition == "filtered" and context.reasons == ("unsupported",)
    call = replace(_make_call(), private_request=context)
    sessions, session, operation, _ = private_writer
    drafts = private_diagnostic_drafts(call, context=operation)
    await sessions.add_messages_atomic(
        session.id, drafts, writer_principal="compose_loop", session_operation_context=operation, audit_only=True
    )

    (row,) = await sessions.get_messages(session.id, limit=None)
    evidence = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
    assert evidence.arguments.disposition == "filtered"
    assert evidence.arguments.reasons == ("unsupported",)
    assert evidence.arguments.content == context.canonical


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["replay", "epoch", "role"])
async def test_provider_context_keeps_existing_replay_and_fence_checks(private_writer, violation) -> None:
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.web.composer.audit_storage import private_diagnostic_drafts

    sessions, session, operation, _ = private_writer
    context = capture_provider_context(messages=[{"role": "user", "content": "first request"}], tools=None)
    call = replace(_make_call(), private_request=context)
    drafts = private_diagnostic_drafts(call, context=operation)
    await sessions.add_messages_atomic(
        session.id, drafts, writer_principal="compose_loop", session_operation_context=operation, audit_only=True
    )
    if violation == "replay":
        changed = capture_provider_context(messages=[{"role": "user", "content": "changed request"}], tools=None)
        drafts = private_diagnostic_drafts(replace(call, private_request=changed), context=operation)
    elif violation == "role":
        drafts = (replace(drafts[0], role="assistant"),)
    else:
        wrong_operation = replace(operation, fence=replace(operation.fence, operation_epoch=operation.fence.operation_epoch + 1))
        drafts = private_diagnostic_drafts(call, context=wrong_operation)
    with pytest.raises(AuditIntegrityError):
        await sessions.add_messages_atomic(
            session.id, drafts, writer_principal="compose_loop", session_operation_context=operation, audit_only=True
        )
    assert len(await sessions.get_messages(session.id, limit=None)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "timeout", "cancelled", "failure", "malformed"])
async def test_gateway_terminal_paths_keep_the_preawait_context(tmp_path, monkeypatch, mode) -> None:
    from elspeth.web.composer.provider_gateway import ProviderGateway, _MalformedLLMResponseError
    from tests.unit.web.composer.test_llm_sampling_config import _settings
    from tests.unit.web.composer.test_service import _make_llm_response

    gateway = ProviderGateway(model="test/model", settings=_settings(tmp_path), endpoint_base_url=None, endpoint_api_key=None)
    recorder = BufferingRecorder()
    messages = [UserMessage("PRIVATE REQUEST BEFORE AWAIT")]
    expected = [{"role": "user", "content": "PRIVATE REQUEST BEFORE AWAIT"}]

    async def completion(
        wire_messages,
        wire_tools,
        *,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
        provider_custody: object | None = None,
    ):
        assert wire_messages == expected
        assert prompt_guard_evidence.for_transport(wire_messages) == expected
        wire_messages[0]["content"] = "MUTATED AFTER SNAPSHOT"
        if mode == "timeout":
            raise TimeoutError
        if mode == "cancelled":
            raise asyncio.CancelledError
        if mode == "failure":
            raise RuntimeError("synthetic provider failure")
        if mode == "malformed":
            raise _MalformedLLMResponseError(
                "synthetic malformed response", provider_metadata=_make_llm_response(content="x").provider_metadata
            )
        return _make_llm_response(content="Reply.")

    monkeypatch.setattr(gateway, "_call_llm", completion)
    if mode == "success":
        await gateway._call_llm_with_audit_body(messages, [], timeout=5, recorder=recorder)
    else:
        with pytest.raises((TimeoutError, asyncio.CancelledError, RuntimeError, _MalformedLLMResponseError)):
            await gateway._call_llm_with_audit_body(messages, [], timeout=5, recorder=recorder)
    assert len(recorder.llm_calls) == 1
    call = recorder.llm_calls[0]
    assert call.private_request is not None
    assert json.loads(call.private_request.canonical)["messages"] == expected
    assert "PRIVATE REQUEST BEFORE AWAIT" not in json.dumps(call.to_dict())


@pytest.mark.asyncio
async def test_planner_context_matches_each_ordered_request_including_feedback(tmp_path, tool_context) -> None:
    from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion

    completion = _ScriptedCompletion(
        _response(("list_sources", {})), _response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)}))
    )
    recorder = BufferingRecorder()
    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)
    assert len(recorder.llm_calls) == len(completion.requests) == 2
    for call, request in zip(recorder.llm_calls, completion.requests, strict=True):
        assert call.private_request is not None
        assert call.private_request.disposition == "retained"
        context = json.loads(call.private_request.canonical)
        assert context["messages"] == request["messages"]
        assert context["tools"] == request["tools"]
    assert recorder.llm_calls[0].private_request != recorder.llm_calls[1].private_request


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["primary", "text", "advisor"])
async def test_real_rendered_composer_prompt_is_reconstructable_on_covered_surfaces(
    tmp_path, monkeypatch, surface, private_writer, test_client
) -> None:
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer import provider_gateway
    from elspeth.web.composer.audit_storage import private_diagnostic_drafts
    from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
    from tests.unit.web.composer.test_llm_sampling_config import _service
    from tests.unit.web.sessions.test_record_audit_grade_view import _get

    service = _service(tmp_path)
    recorder = BufferingRecorder()
    requests = []

    async def completion(*, prompt_guard_evidence: DetachedPromptGuardEvidence, **kwargs):
        assert prompt_guard_evidence.for_transport(kwargs["messages"]) == kwargs["messages"]
        requests.append(deepcopy({key: kwargs[key] for key in ("messages", "tools") if key in kwargs}))
        return litellm.ModelResponse(
            model="test/model",
            choices=[{"message": {"role": "assistant", "content": "Ordinary reply.", "tool_calls": None}}],
            usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    prompt = service._composer_skill_text
    assert len(prompt) > 65_536
    messages: list[ComposerMessage] = [SystemMessage(prompt), UserMessage("Explain the required input.")]
    if surface == "primary":
        tools = provider_gateway.composer_loop_tool_definitions(ToolContractDialect.NONE)
        await service._provider_gateway._call_llm_with_audit_body(messages, tools, timeout=5, recorder=recorder)
    elif surface == "text":
        await service._provider_gateway._call_text_llm_with_audit_body(messages, timeout=5, recorder=recorder)
    else:
        await service._advisor_checkpoint._call_advisor_with_audit_body(
            advisor_request(problem_summary="Inspect the draft."),
            recorder=recorder,
        )
    assert len(requests) == len(recorder.llm_calls) == 1
    context = recorder.llm_calls[0].private_request
    assert context is not None and context.disposition == "retained"
    captured = json.loads(context.canonical)
    assert captured["messages"] == requests[0]["messages"]
    assert captured["tools"] == requests[0].get("tools")
    sessions, session, operation, _ = private_writer
    drafts = private_diagnostic_drafts(recorder.llm_calls[0], context=operation)
    for _ in range(2):
        await sessions.add_messages_atomic(
            session.id, drafts, writer_principal="compose_loop", session_operation_context=operation, audit_only=True
        )
    rows = await sessions.get_messages(session.id, limit=None)
    assert len(rows) == len(drafts)
    restored = [ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id)) for row in rows]
    request = next(item for item in restored if item.status == "provider_request")
    assert request.arguments.content == context.canonical
    assert all(row.composition_state_id is None for row in rows)
    monkeypatch.setattr(test_client.app.state, "session_service", sessions)
    monkeypatch.setattr(test_client.app.state, "phase3_engine", sessions._engine)
    private = await _get(test_client, f"/api/sessions/{session.id}/diagnostic-evidence?limit=5")
    assert private.status_code == 200
    assert "prepared_litellm_messages_and_tools" in json.dumps(private.json())
    public = await _get(test_client, f"/api/sessions/{session.id}/messages")
    assert public.status_code == 200
    assert "prepared_litellm_messages_and_tools" not in json.dumps(public.json())


def _real_planner_tools() -> list[dict[str, object]]:
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.pipeline_planner import planner_tool_definitions

    return planner_tool_definitions(dialect=ToolContractDialect("openai_strict"))


def test_owned_tool_list_is_recorded_without_credential_scanning() -> None:
    tools = _real_planner_tools()
    tools[0]["function"]["description"] = SYNTHETIC_OPENAI_KEY

    context = capture_provider_context(messages=_messages(), tools=tools)

    assert context.disposition == "retained"
    assert json.loads(context.canonical)["tools"] == tools


@pytest.mark.parametrize("role", ["system", "developer"])
def test_owned_instruction_text_is_recorded_without_credential_scanning(role: str) -> None:
    message = {"role": role, "content": "Package guidance names " + SYNTHETIC_OPENAI_KEY}

    context = capture_provider_context(messages=[message], tools=None)

    assert context.disposition == "retained"
    assert json.loads(context.canonical)["messages"] == [message]


def test_one_untrusted_hit_does_not_discard_other_request_slots() -> None:
    messages = [
        {"role": "system", "content": "Package guidance."},
        {"role": "user", "content": SYNTHETIC_OPENAI_KEY},
        {"role": "user", "content": "keep this ordinary request text"},
    ]

    context = capture_provider_context(messages=messages, tools=_tools())
    payload = json.loads(context.canonical)

    assert context.disposition == "filtered"
    assert payload["messages"][0] == messages[0]
    assert payload["messages"][1]["content"] == "<redacted-secret>"
    assert payload["messages"][2] == messages[2]
    assert payload["tools"] == _tools()


def test_explicitly_owned_reference_is_not_scanned_but_unmarked_message_is() -> None:
    owned = lower_for_provider((UserMessage(SYNTHETIC_OPENAI_KEY, trust=PromptGuardTrust.REFERENCE),))
    owned_context = capture_provider_context(messages=owned.messages, tools=None, evidence=owned.evidence)
    assert owned_context.disposition == "retained"

    unmarked = lower_for_provider((UserMessage(SYNTHETIC_OPENAI_KEY),))
    unmarked_context = capture_provider_context(messages=unmarked.messages, tools=None, evidence=unmarked.evidence)
    assert unmarked_context.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in unmarked_context.canonical


@pytest.mark.parametrize(
    ("tool_name", "expected_disposition"),
    [
        ("get_pipeline_state", "retained"),
        ("get_plugin_schema", "retained"),
        ("get_blob_content", "filtered"),
        ("read_attachment", "filtered"),
        ("inspect_source", "filtered"),
    ],
)
def test_only_explicitly_owned_graph_and_catalog_results_skip_scanning(tool_name: str, expected_disposition: str) -> None:
    arguments = '{"_elspeth_no_arguments":true}'
    result = '{"api_key":"AKIAABCDEFGHIJKLMNOP"}'  # secret-scan: allow-this-line
    records = (
        AssistantMessage(None, (ToolCallRecord("call-1", tool_name, arguments),)),
        ToolResultMessage(
            "call-1",
            result,
            (PromptGuardContentPart(result),),
            ToolResultOrigin(tool_name, ToolResultVariant.COMPLETED),
        ),
    )
    projection = lower_for_provider(records)

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)

    assert context.disposition == expected_disposition


def test_new_tool_result_without_an_ownership_entry_is_scanned_by_default() -> None:
    result = '{"note":"ordinary"}'
    projection = lower_for_provider(
        (
            ToolResultMessage(
                "future-call",
                result,
                (PromptGuardContentPart(result),),
                ToolResultOrigin("future_tool", ToolResultVariant.COMPLETED),
            ),
        )
    )

    assert projection.evidence.credential_scan_message_indexes == frozenset({0})


def test_real_main_loop_current_user_message_is_scanned_in_the_record() -> None:
    from tests.unit.web.composer.test_prompts import _empty_state, _stub_catalog, build_messages

    projection = lower_for_provider(build_messages([], _empty_state(), SYNTHETIC_OPENAI_KEY, _stub_catalog()))

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)

    assert context.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in context.canonical


def test_real_planner_request_message_is_scanned_in_the_record() -> None:
    from elspeth.web.composer.pipeline_planner import _planner_request_message

    projection = lower_for_provider((_planner_request_message({"intent": SYNTHETIC_OPENAI_KEY}),))

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)

    assert context.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in context.canonical


def test_real_hatch_transcript_message_is_scanned_in_the_record() -> None:
    from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
    from elspeth.web.composer.pipeline_planner import _hatch_transcript_message

    payload = {
        "events": [{"role": "user", "content": SYNTHETIC_OPENAI_KEY}],
        "availability_gaps": [],
        "current_request_ref": "initial_planner_request.intent",
        "scope": "planner",
    }
    transcript = AdvisorVisibleTranscript("", "binding", json.dumps(payload), "semantic")
    projection = lower_for_provider((_hatch_transcript_message(transcript),))

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)

    assert context.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in context.canonical


def test_real_reply_stage_quoted_file_result_is_scanned_in_the_record() -> None:
    from elspeth.web.composer.service import _reply_only_messages

    arguments = '{"blob_id":"blob"}'
    result = json.dumps({"success": True, "data": {"content": SYNTHETIC_OPENAI_KEY}})
    history = [
        AssistantMessage(None, (ToolCallRecord("file-call", "get_blob_content", arguments),)),
        ToolResultMessage(
            "file-call",
            result,
            (PromptGuardContentPart(result),),
            ToolResultOrigin("get_blob_content", ToolResultVariant.COMPLETED),
        ),
    ]
    projection = lower_for_provider(_reply_only_messages(history))

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)

    assert context.disposition == "filtered"
    assert SYNTHETIC_OPENAI_KEY not in context.canonical


def test_recognized_credential_replaces_only_its_assistant_content_block() -> None:
    content = AssistantTextBlocks.from_blocks(
        [
            {"type": "text", "text": SYNTHETIC_OPENAI_KEY},
            {"type": "text", "text": "keep this sibling"},
        ]
    )
    projection = lower_for_provider((AssistantMessage(content),))

    context = capture_provider_context(messages=projection.messages, tools=None, evidence=projection.evidence)
    captured = json.loads(context.canonical)

    assert context.disposition == "filtered"
    assert captured["messages"][0]["content"] == [
        {"type": "text", "text": "<redacted-secret>"},
        {"type": "text", "text": "keep this sibling"},
    ]


def test_credential_scan_positions_are_inside_the_bound_message_sequence() -> None:
    projection = lower_for_provider((UserMessage("ordinary"),))

    with pytest.raises(AuditIntegrityError, match="Credential-scan evidence lacks exact message positions"):
        replace(projection.evidence, credential_scan_message_indexes=frozenset({1}))


def test_capture_refuses_non_evidence_objects() -> None:
    context = capture_provider_context(messages=[{"role": "user", "content": "ordinary"}], tools=None, evidence=object())

    assert context.disposition == "unavailable"
    assert context.reasons == ("unsupported",)


def test_every_production_capture_call_supplies_bound_evidence() -> None:
    from elspeth.web.composer import advisor_checkpoint, pipeline_planner, provider_gateway

    expected_calls = {advisor_checkpoint: 1, pipeline_planner: 1, provider_gateway: 2}
    for module, expected_count in expected_calls.items():
        tree = ast.parse(inspect.getsource(module))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "capture_provider_context"
        ]
        assert len(calls) == expected_count
        assert all(any(keyword.arg == "evidence" for keyword in call.keywords) for call in calls)
