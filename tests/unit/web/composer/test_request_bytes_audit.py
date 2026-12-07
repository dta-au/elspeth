"""Base-first pins for capability, fit, call and delivery records."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from elspeth.contracts.composer_llm_audit import ComposerContextBudgetRecord, ComposerLLMCallStatus, ToolContractDialect
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import detach_prompt_guard_messages
from elspeth.web.composer.capability_skill import build_planner_capability_manifest, render_with_pipeline_capabilities
from elspeth.web.composer.context_budget import ContextBudgetPolicy
from elspeth.web.composer.context_budget_history import ContextBudgetHistory, request_anchor
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.composer.pipeline_planner import _fit_planner_context_budget, _planner_request_message, planner_tool_definitions
from elspeth.web.composer.provider_context import capture_provider_context
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools.schema_contract import canonical_set_pipeline_schema
from elspeth.web.composer.turn_effects import TurnEvidence

from ._request_pin_inputs import audit_inputs


def _manifest() -> bytes:
    # capability_skill.py:155-159 and pipeline_planner.py:1794-1814 produce these inputs.
    messages = [{"role": "system", "content": render_with_pipeline_capabilities("Overlay.")}]
    tools = planner_tool_definitions(dialect=ToolContractDialect.NONE)
    manifest = build_planner_capability_manifest(messages=messages, tools=tools, canonical_schema=canonical_set_pipeline_schema())
    return canonical_json(
        (
            manifest.planner_implementation_id,
            manifest.capability_core_hash,
            manifest.canonical_schema_hash,
            manifest.effective_tool_hash,
            manifest.rendered_prompt_hash,
        )
    ).encode()


def _planner_fit_result() -> tuple[list[dict], ComposerContextBudgetRecord]:
    messages = [
        {"role": "system", "content": "Skill \u03b1"},
        {"role": "user", "content": "Reference \u03b2"},
        _planner_request_message({"intent": "make a graph", "current_state": {"nodes": []}}),
    ]
    policy = ContextBudgetPolicy(max_prompt_tokens=10000, max_request_bytes=10000, shed_above=0.9, shed_to=0.8)
    fitted, record = _fit_planner_context_budget(
        messages=messages,
        tools=[],
        request_conversation_context=None,
        hatch_transcript_index=None,
        hatch_transcript=None,
        surface="planner",
        policy=policy,
        history=ContextBudgetHistory.empty(),
        model="model",
        earlier_calls=(),
        mark_for_cache=False,
    )
    return fitted, record


def _planner_fit() -> bytes:
    fitted, record = _planner_fit_result()
    return canonical_json((detach_prompt_guard_messages(fitted)[0], record.to_dict())).encode()


def _call(*, tools_present: bool, with_budget: bool = False) -> bytes:
    messages, tools = audit_inputs()
    context_budget = None
    if with_budget:
        fitted, context_budget = _planner_fit_result()
        messages = detach_prompt_guard_messages(fitted)[0]
        tools = []
    with patch("elspeth.web.composer.llm_response_parsing.time.monotonic_ns", return_value=2_000_000_000):
        call = build_llm_call_record(
            model_requested="model",
            messages=messages,
            tools=tools if tools_present else None,
            status=ComposerLLMCallStatus.SUCCESS,
            started_at=datetime(2020, 1, 1, tzinfo=UTC),
            started_ns=1_000_000_000,
            temperature=None,
            seed=None,
            context_budget=context_budget,
        )
    return canonical_json(call.to_dict()).encode()


def _anchor_previous(*, changed: bool) -> bytes:
    messages, _ = audit_inputs()
    private = capture_provider_context(messages=messages, tools=None)
    with patch("elspeth.web.composer.llm_response_parsing.time.monotonic_ns", return_value=2_000_000_000):
        previous = build_llm_call_record(
            model_requested="model",
            messages=messages,
            tools=None,
            status=ComposerLLMCallStatus.SUCCESS,
            started_at=datetime(2020, 1, 1, tzinfo=UTC),
            started_ns=1_000_000_000,
            temperature=None,
            seed=None,
            private_request=private,
        )
    previous = replace(previous, prompt_tokens=40)
    if changed:
        messages[-1] = {"role": "user", "content": "Please continue!"}
    anchor = request_anchor(calls=(previous,), model="model", dialect=None, messages=messages, tools=None, mutable_positions=frozenset({1}))
    return canonical_json((anchor.tokens, anchor.wire_bytes, anchor.shared_bytes, anchor.authored_bytes, anchor.reason)).encode()


def _delivery(*, tools_present: bool) -> bytes:
    messages, tools = audit_inputs()
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    evidence = TurnEvidence(
        session_id=None,
        session_operation_context=None,
        request_id="request-1",
        request="Please continue",
        initial_state_id=None,
        initial_state=state,
    )
    attempt = evidence.prepare_delivery(messages, previous_calls=(), tools=tools if tools_present else None, scope="primary")
    return canonical_json(
        (
            attempt.scope,
            attempt.generation,
            attempt.registration_revision,
            attempt.messages_hash,
            attempt.tools_hash,
            sorted(attempt.previous_call_ids),
            len(attempt.pages),
        )
    ).encode()


CASES: dict[str, Callable[[], bytes]] = {
    "05.anchor.shared": lambda: _anchor_previous(changed=False),
    "05.anchor.changed": lambda: _anchor_previous(changed=True),
    "06.capability.manifest": _manifest,
    "07.planner.fit": _planner_fit,
    "14.call.tools": lambda: _call(tools_present=True),
    "14.call.no_tools": lambda: _call(tools_present=False),
    "14.call.budget": lambda: _call(tools_present=True, with_budget=True),
    "18.delivery.tools": lambda: _delivery(tools_present=True),
    "18.delivery.no_tools": lambda: _delivery(tools_present=False),
}


EXPECTED: dict[str, str] = {
    "05.anchor.shared": "d3e1df237612c46726134c16c7afd0d673452f0b25bf11414e01f3e740cfe6da",
    "05.anchor.changed": "27e4ae35655fc3fac42aa4f424d621e4bc56b1fb9f5d71cb63833601c5a0df4f",
    "06.capability.manifest": "a5c62daf03a67660b521a1a7edc34313532de95f8245fced88f64533e431b5f8",
    "07.planner.fit": "c188c0bb70d549ddef2bb67ab2f2df69b9abf5ca15eb6d9d1b7f4dbc522bbfa0",
    "14.call.tools": "4180912c227d5df6780861d0d5f08b1fa7a1c16d509dde472b885b48415b63b3",
    "14.call.no_tools": "0acd18bfeeb5e878362643d46e8ba63653acf7e26e3bc9e5250e7f7c0a2ca937",
    "14.call.budget": "ce6a4a595048a1ca1ab33c3cf763f92e99912cb494ca31368f9bdcd0bc6fa900",
    "18.delivery.tools": "36de3d80af4ed320691f96159f38343e715c8173037cce6e213650c01e8f8490",
    "18.delivery.no_tools": "9a739e80edde80173d51c780804998ac71d2b60540ac9136a77f77a505d231ba",
}


@pytest.mark.parametrize("case_id", CASES)
def test_request_bytes(case_id: str) -> None:
    assert hashlib.sha256(CASES[case_id]()).hexdigest() == EXPECTED[case_id]
