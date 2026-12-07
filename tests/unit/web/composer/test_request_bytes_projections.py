"""Base-first pins for message-derived evidence and audit projections."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import detach_prompt_guard_evidence, detach_prompt_guard_messages
from elspeth.web.composer.advisor_abandonment import _record, build_abandonment_review
from elspeth.web.composer.advisor_content import PreparedAdvisorContent, scan_prepared_advisor_content
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.control_messages import anti_anchor_control_envelope, replay_composer_control_message
from elspeth.web.composer.prompt_guard import _request
from elspeth.web.composer.provider_thinking import attach_provider_thinking
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tool_batch import _replace_llm_tool_call_arguments
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.protocol import ChatMessageRecord
from elspeth.web.sessions.routes._helpers import _composer_chat_history

from ._request_pin_inputs import projection_inputs


def _rewrite() -> bytes:
    messages, _ = projection_inputs(trust=False)
    _replace_llm_tool_call_arguments(
        messages, tool_call_id="call-1", arguments={"z": 3, "a": 4}, dialect=ToolContractDialect.NONE, semantic=True
    )
    return canonical_json(detach_prompt_guard_messages(messages)[0]).encode()


def _detach(*, trust: bool) -> bytes:
    messages, _ = projection_inputs(trust=trust)
    evidence = detach_prompt_guard_evidence(messages)
    projected = {
        "messages": evidence.messages,
        "trusted": sorted(evidence.trusted_message_indexes),
        "content_parts": [
            None if parts is None else [(part.text, part.trust.value if part.trust else None) for part in parts]
            for parts in evidence.content_parts
        ],
        "argument_parts": [
            None if parts is None else [(entry.tool_call_index, [part.text for part in entry.parts]) for entry in parts]
            for parts in evidence.tool_argument_parts
        ],
    }
    return canonical_json(projected).encode()


def _guard(*, thinking: bool = False) -> bytes:
    messages, tools = projection_inputs()
    if thinking:
        messages[2] = attach_provider_thinking(messages[2], [{"type": "thinking", "thinking": "reason", "signature": "sig"}])
    evidence = detach_prompt_guard_evidence(messages)
    units: list[tuple[str, str]] = []
    request, supported = _request(
        policy_fingerprint="policy-1",
        role="composer",
        messages=evidence.messages,
        tools=tools,
        user_prompt="Please continue",
        trusted_message_indexes=evidence.trusted_message_indexes,
        content_parts=evidence.content_parts,
        tool_argument_parts=evidence.tool_argument_parts,
        thinking_parts=evidence.thinking_parts,
        units_out=units,
    )
    return json.dumps(
        (request.user_prompt, request.documents, request.request_hash, supported, units),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def _advisor_content() -> bytes:
    messages, _ = projection_inputs(trust=False, tool_calls=None)
    residual = scan_prepared_advisor_content(messages, (PreparedAdvisorContent(4, "Please continue"),), role="advisor")
    return canonical_json(residual).encode()


def _transcript() -> bytes:
    messages, _ = projection_inputs(trust=False)
    owner = AdvisorTranscriptOwner(request="Please continue")
    owner.observe_messages(messages)
    snapshot = owner.snapshot()
    return snapshot.provider_json.encode()


def _transcript_effective_arguments() -> bytes:
    messages, _ = projection_inputs(trust=False)
    assistant = messages[2]
    owner = AdvisorTranscriptOwner(request="Please continue")
    owner.record_provider_reply(provider_call_id="provider-1", message=assistant, admission="received_unadmitted")
    _replace_llm_tool_call_arguments(
        messages, tool_call_id="call-1", arguments={"z": 3, "a": 4}, dialect=ToolContractDialect.NONE, semantic=True
    )
    owner.observe_messages([assistant])
    return owner.snapshot().provider_json.encode()


def _abandonment() -> bytes:
    record = _record("logical transcript record 1, role=tool", '{"result":"\u03b3"}')
    return canonical_json(detach_prompt_guard_messages([record.provider_message()])[0]).encode()


def _abandonment_review() -> bytes:
    messages, _ = projection_inputs()
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="policy-1",
        principal_scope="test",
        available=frozenset(),
        unavailable=(),
        selected=(),
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="gen-1",
    )
    review = build_abandonment_review(
        request="Please continue",
        state=state,
        plugin_snapshot=snapshot,
        messages=messages,
        request_identity="request-1",
        request_scope=(None, None, "request-1"),
        registration_revision=0,
    )
    records = [
        (record.label, record.content, [(part.text, part.trust.value if part.trust else None) for part in record.parts])
        for record in review.records
    ]
    return canonical_json((review.binding, review.request_hash, review.graph_hash, review.policy_hash, records)).encode()


def _control() -> bytes:
    content = "Control notice \u03b1"
    envelope = anti_anchor_control_envelope(content)
    replay = replay_composer_control_message(stored_role="audit", writer_principal="compose_loop", content=content, tool_calls=[envelope])
    return canonical_json((envelope, replay)).encode()


def _history() -> bytes:
    session = UUID("00000000-0000-0000-0000-000000000001")
    when = datetime(2020, 1, 1, tzinfo=UTC)
    rows = [
        ChatMessageRecord(
            id=session, session_id=session, role="user", content="Please continue", created_at=when, writer_principal="route_user_message"
        ),
        ChatMessageRecord(
            id=UUID("00000000-0000-0000-0000-000000000002"),
            session_id=session,
            role="audit",
            content="Control notice",
            created_at=when,
            writer_principal="compose_loop",
            tool_calls=[anti_anchor_control_envelope("Control notice")],
        ),
    ]
    return canonical_json(_composer_chat_history(rows)).encode()


def _thinking(*, present: bool) -> bytes:
    messages, _ = projection_inputs(trust=False)
    message = messages[2]
    if present:
        message = attach_provider_thinking(
            message, [{"type": "thinking", "thinking": "reason", "signature": "sig"}, {"type": "redacted_thinking", "data": "opaque"}]
        )
    evidence = detach_prompt_guard_evidence([message])
    return canonical_json(evidence.messages).encode()


CASES: dict[str, Callable[[], bytes]] = {
    "09.rewrite.arguments": _rewrite,
    "10.guard.evidence": lambda: _detach(trust=True),
    "10.guard.no_trust": lambda: _detach(trust=False),
    "11.guard.documents": _guard,
    "11.guard.thinking": lambda: _guard(thinking=True),
    "12.advisor.content": _advisor_content,
    "16.transcript.events": _transcript,
    "16.transcript.effective_arguments": _transcript_effective_arguments,
    "17.abandonment.record": _abandonment,
    "17.abandonment.review": _abandonment_review,
    "19.control.replay": _control,
    "19.history.replay": _history,
    "20.thinking.present": lambda: _thinking(present=True),
    "20.thinking.absent": lambda: _thinking(present=False),
}


EXPECTED: dict[str, str] = {
    "09.rewrite.arguments": "be92f59992e0a39af0545eaca2f4ce3d02be3442e9c8e55414e4e964650a0e18",
    "10.guard.evidence": "6d67adbdc387afe358c6c2ee9c83a375d395d9c4b5f10afe735c42b9cb38aafb",
    "10.guard.no_trust": "c760a5764ef520dbf99f52c90281a41b05e32df8469daf88e6e18ef8e7319cb3",
    "11.guard.documents": "105396d22439f7e955d766a497d48b79e40eb19d0e922c4d6877cab16aafd66c",
    "11.guard.thinking": "9e4a3210b8ab69c85ed49c601163ca11cd97ded402bacba98ab44d83b59c4373",
    "12.advisor.content": "b98ed529c4c21730b729096f1485840f508de776cc7903319fa794b02f5332b1",
    "16.transcript.events": "63ef7ac7d795d6d06c4de7692f9499f5370997df5e862836d510564bee6f1c86",
    "16.transcript.effective_arguments": "bb6790e1e48ada7b811e747f7060d60e5b84495c89ef1448edd2dcad79410bab",
    "17.abandonment.record": "41237b19c277cacf56d2e7a3add6e5314a5df63f1501b0d2bb75c20113abddd2",
    "17.abandonment.review": "ec70cfea7abf54839f2c22f344b6ff63eb34bf4c7cdfead99a7458f00188af97",
    "19.control.replay": "a3127b119c0e5f1e102c23dc8ef843134d84b52126d0c15f00a39e39f335b2eb",
    "19.history.replay": "b5ad6769e5ff38df2f2c2e8776b7e4c13ee9fa80caf94e0ce132f065d3dce1ce",
    "20.thinking.present": "f57ac09af520a74ef516f26190fb77e4eeb311a95af1a3a159e1386be943aa6f",
    "20.thinking.absent": "9450f8bca698dd913eba8b6e3059b24b2230e0d1d1b59cdf84c511e14dc5b528",
}


@pytest.mark.parametrize("case_id", CASES)
def test_request_bytes(case_id: str) -> None:
    assert hashlib.sha256(CASES[case_id]()).hexdigest() == EXPECTED[case_id]
