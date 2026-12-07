"""Base-first pins for remaining synchronous REQUEST producers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import pytest

from elspeth.contracts.chat_parts import ImagePart, TextPart, parts_hash
from elspeth.contracts.hashing import canonical_json
from elspeth.plugins.transforms.llm.langfuse import ActiveLangfuseTracer
from elspeth.web.composer.advisor_abandonment import deployment_capability_record
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.pipeline_planner import (
    _canonical_schema_feedback,
    _feedback_content_parts,
    _ParsedToolCall,
    _PlannerArgumentRejection,
    _serialize_provider_discovery_result,
    argument_error_response,
)
from elspeth.web.composer.prompts import build_run_diagnostics_messages
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.provider_context import _tools_memo_key
from elspeth.web.composer.reply_stage_refusal import ReplyStageRefusal
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.turn_effects import AdvisorPublicationReview
from tests.unit.plugins.llm.test_langfuse_tracer import _ROW_PARENT
from tests.unit.web.composer.test_prompts import StubCatalog, _empty_state, _trained_policy_context

from ._request_pin_inputs import projection_inputs


def _parts(*, reverse: bool = False, null_blob: bool = False) -> bytes:
    image = ImagePart.from_bytes(format="png", data=b"\x89PNG\r\n\x1a\nimage-payload", blob_ref=None if null_blob else "blob-1")
    content = (TextPart("look \u03b1"), image)
    return parts_hash(content[::-1] if reverse else content).encode("ascii")


def _memo(*, empty: bool = False) -> bytes:
    tools = [] if empty else [{"z": 1, "a": "\u03b1"}]
    return _tools_memo_key(tools).encode("ascii")


class _TraceClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def start_as_current_observation(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs["as_type"] == "generation":
            return nullcontext(self)
        return nullcontext()

    def update(self, **kwargs: Any) -> None:
        pass


def _langfuse(*, error: bool, system: str | None) -> bytes:
    client = _TraceClient()
    tracer = ActiveLangfuseTracer(transform_name="pin", client=client)
    if error:
        tracer.record_error(
            parent=_ROW_PARENT, query_name="q", prompt="\u03b1", error_message="failed", model="model", system_prompt=system
        )
    else:
        tracer.record_success(
            parent=_ROW_PARENT, query_name="q", prompt="\u03b1", response_content="ok", model="model", system_prompt=system
        )
    generation = client.calls[1]
    assert list(generation) == ["as_type", "name", "model", "input"]
    messages = generation["input"]
    assert [list(message) for message in messages] == (
        [["role", "content"], ["role", "content"]] if system is not None else [["role", "content"]]
    )
    assert [message["role"] for message in messages] == (["system", "user"] if system is not None else ["user"])
    return canonical_json(messages).encode("utf-8")  # Test framing: audit projection has no serializer.


def _catalog(*, state: bool) -> bytes:
    from elspeth.web.composer.prompts import build_catalog_context_string, build_context_string

    catalog = StubCatalog()
    view, snapshot = _trained_policy_context(catalog)
    if state:
        return build_context_string(_empty_state(), view, plugin_snapshot=snapshot, schemas_loaded=frozenset()).encode("utf-8")
    return build_catalog_context_string(view, plugin_snapshot=snapshot).encode("utf-8")


def _diagnostics(*, empty: bool) -> bytes:
    snapshot = {} if empty else {"z": [], "a": "\u03b1"}
    messages = build_run_diagnostics_messages(snapshot)
    assert [list(message) for message in messages] == [
        ["role", "content", "_elspeth_prompt_guard_trust"],
        ["role", "content", "_elspeth_prompt_guard_content_parts"],
    ]
    return messages[1]["content"].encode("utf-8")


def _transcript_binding(*, empty: bool) -> bytes:
    messages, _ = projection_inputs(trust=False)
    owner = AdvisorTranscriptOwner(request="Please continue")
    if not empty:
        owner.observe_messages(messages)
    snapshot = owner.snapshot()
    return snapshot.binding.encode("ascii")


def _abandonment_catalog() -> bytes:
    catalog = StubCatalog()
    _, snapshot = _trained_policy_context(catalog)
    record = deployment_capability_record(snapshot)
    assert record.label == "current deployment capabilities"
    return record.content.encode("utf-8")


def _publication(*, candidate: bool) -> bytes:
    from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript

    payload = json.dumps({"current_request": "\u03b1", "candidate_reply": "\u03b2", "saved_effects": []}, ensure_ascii=False)
    transcript = AdvisorVisibleTranscript(request="\u03b1", binding="binding", provider_json="{}", semantic_binding="semantic")
    review = AdvisorPublicationReview(
        binding="review",
        semantic_repair_key="repair",
        payload_json=payload,
        provider_payload_json=payload,
        transcript=transcript,
        candidate_event_id="event-1" if candidate else None,
    )
    return review.provider_review_context_json().encode("utf-8")


def _publication_payload(*, provider: bool) -> bytes:
    from tests.unit.web.composer.test_turn_effects import _evidence, _state

    review = _evidence().review_candidate(candidate="Inspect", request="Inspect", current_state=_state())
    content = review.provider_payload_json if provider else review.payload_json
    projection = json.loads(content)
    assert list(projection)[:3] == ["candidate_reply", "current_request", "current_graph_hash"]
    return content.encode("utf-8")


def _planner_feedback(*, violations: bool) -> bytes:
    feedback = _canonical_schema_feedback(
        ({"path": "nodes.0", "message": "invalid \u03b1"},) if violations else (), violations_withheld=1 if violations else 0
    )
    assert list(feedback) == ["success", "validation"]
    assert list(feedback["validation"]) == ["is_valid", "errors"]
    assert len(feedback["validation"]["errors"]) == 1
    parts = _feedback_content_parts(feedback)
    content = canonical_json(feedback)
    assert "".join(part.text for part in parts) == content
    return content.encode("utf-8")


def _planner_discovery_envelope(*, repair_message: str | None) -> bytes:
    state = _empty_state()
    error = ToolArgumentError(argument="plugin_type", expected="kind", actual_type="str", code="DISCOVERY_ONLY")
    result = ToolResult(success=False, updated_state=state, validation=state.validate(), affected_nodes=(), data={"private": "omitted"})
    rejection = _PlannerArgumentRejection(result, argument_error_response(error), repair_message=repair_message)
    encoded = _serialize_provider_discovery_result(
        call=_ParsedToolCall(call_id="arg-error", name="get_plugin_schema", raw_arguments="{}", arguments={}),
        result=rejection,
    )
    projection = json.loads(encoded)
    assert list(projection) == (
        ["success", "validation", "affected_nodes", "version", "data", "message"]
        if repair_message is not None
        else ["success", "validation", "affected_nodes", "version", "data"]
    )
    assert "private" not in encoded
    return encoded.encode("utf-8")


def _refusal() -> bytes:
    refusal = ReplyStageRefusal(
        ceiling="bytes",
        estimated_tokens=10,
        request_wire_bytes=30,
        max_prompt_tokens=5,
        max_request_bytes=20,
        largest_component="tools",
    )
    envelope = refusal.envelope()
    assert list(envelope) == [
        "_kind",
        "schema",
        "reason",
        "ceiling",
        "estimated_tokens",
        "request_wire_bytes",
        "max_prompt_tokens",
        "max_request_bytes",
        "largest_component",
    ]
    return canonical_json(envelope).encode("utf-8")


CASES: dict[str, Callable[[], bytes]] = {
    "13b.memo.tools": _memo,
    "13b.memo.empty": lambda: _memo(empty=True),
    "16b.transcript.binding": lambda: _transcript_binding(empty=False),
    "16b.transcript.empty": lambda: _transcript_binding(empty=True),
    "17a.abandonment.catalog": _abandonment_catalog,
    "18b.publication.candidate": lambda: _publication(candidate=True),
    "18b.publication.no_candidate": lambda: _publication(candidate=False),
    "18b.publication.payload": lambda: _publication_payload(provider=False),
    "18b.publication.provider_payload": lambda: _publication_payload(provider=True),
    "21.parts.ordered": _parts,
    "21.parts.reversed": lambda: _parts(reverse=True),
    "21.parts.null_blob": lambda: _parts(null_blob=True),
    "22.langfuse.success.system": lambda: _langfuse(error=False, system="skill"),
    "22.langfuse.success.no_system": lambda: _langfuse(error=False, system=None),
    "22.langfuse.error.system": lambda: _langfuse(error=True, system="skill"),
    "22.langfuse.error.no_system": lambda: _langfuse(error=True, system=None),
    "23a.catalog": lambda: _catalog(state=False),
    "23a.state": lambda: _catalog(state=True),
    "23b.diagnostics": lambda: _diagnostics(empty=False),
    "23b.diagnostics.empty": lambda: _diagnostics(empty=True),
    "26a.discovery.no_message": lambda: _planner_discovery_envelope(repair_message=None),
    "26a.discovery.empty_message": lambda: _planner_discovery_envelope(repair_message=""),
    "26a.discovery.message": lambda: _planner_discovery_envelope(repair_message="Try again."),
    "26b.planner.feedback": lambda: _planner_feedback(violations=True),
    "26b.planner.feedback.empty": lambda: _planner_feedback(violations=False),
    "27.reply.refusal": _refusal,
}


EXPECTED: dict[str, str] = {
    "13b.memo.tools": "c8c2c5bc8e3b98524a033e566ea86d10ab3ac7d0e218daf142cfa3e1ce407368",
    "13b.memo.empty": "a117288688ad59388f308b82aa30755bcd67d6461625521d70a42c11912dcc05",
    "16b.transcript.binding": "7f2609228fb84c11bdab73ef7f14cf9a17caf39d23a2d6e4b13c8d2dcce4d538",
    "16b.transcript.empty": "b41f88d1139b03bf0ca7d9a3ebce04df5f5a0025678eea9669523c2dfe2774a5",
    "17a.abandonment.catalog": "71619149cf099da05fce6bc62e13181d6aa4f6de2ed54f9dad2cc59d23b8ce47",
    "18b.publication.candidate": "18f0bfe9b523d9305f713cccdc55a84662ac9123dcf876851902581855efcd65",
    "18b.publication.no_candidate": "af36945b7854b802082cc5c25e3a238544df486e727e1e55f85b6055f545337d",
    "18b.publication.payload": "2d25c5f7355c75e2a48a6bcdbd7871868efd543b3d9b16d1a5fcb82383f35a8a",
    "18b.publication.provider_payload": "2d25c5f7355c75e2a48a6bcdbd7871868efd543b3d9b16d1a5fcb82383f35a8a",
    "21.parts.ordered": "85f28cb90f61967f20625ee05a0691491ca0f24cf8cb21d0d4ebc352ca14bd14",
    "21.parts.reversed": "7c5ae8bdbabccc01d40c97ff2ee5f0ee0abd324a0b3fff70bcdc520ff2609281",
    "21.parts.null_blob": "65b5bba7d8b7218cce8c6fb76ce86a918ef3e02711cac034f2618ebde977b3aa",
    "22.langfuse.success.system": "1e2cb536a16a6c65c4700677685e6b74a1b6a62b91cc175e6f59519d85303566",
    "22.langfuse.success.no_system": "d26a7b958ec3690ebd5a6c43fad3dd3a5755d3081da08e95f41a732ebbe64868",
    "22.langfuse.error.system": "1e2cb536a16a6c65c4700677685e6b74a1b6a62b91cc175e6f59519d85303566",
    "22.langfuse.error.no_system": "d26a7b958ec3690ebd5a6c43fad3dd3a5755d3081da08e95f41a732ebbe64868",
    "23a.catalog": "81b1b0605e3ac180768ba4a396dd6db390a62a2cfcc37d53208e4344171d2173",
    "23a.state": "8475dfb69241fdf19505d8ee42491a96a6c0e46d95527d9afce2c671fbf4e845",
    "23b.diagnostics": "73ca9f92a3ac44bde9d5efafcfcc555a69e1bdfee2379a099ef7997b66bda560",
    "23b.diagnostics.empty": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
    "26a.discovery.no_message": "6bc4012c2cb3fbfbb0befd3fa8de8f67a439c53c8365892d4480b39322ce5c2a",
    "26a.discovery.empty_message": "bb686354f3e49513defcb8ed57a8bbb48c5713678bc9f0b882d7c84946a26402",
    "26a.discovery.message": "40c7ac3b393685f623ea92e39154cca24be353a154035b78ac20a7bb77d83424",
    "26b.planner.feedback": "7b73d394fb34b93824ee726003ebe7ae97eeffff5c78e6f51451cf14f90ffe9f",
    "26b.planner.feedback.empty": "726487e0295be095a7713daa3c42869b94940c57e0ebb4483a39d38e7a99e8e9",
    "27.reply.refusal": "9b260f32035e2c26fe6834b634581a252c4266617b5d4c19eead50fac218bd85",
}


@pytest.mark.parametrize("case_id", CASES)
def test_request_bytes(case_id: str) -> None:
    digest = hashlib.sha256(CASES[case_id]()).hexdigest()
    assert digest == EXPECTED[case_id], f"{case_id} observed {digest}"
