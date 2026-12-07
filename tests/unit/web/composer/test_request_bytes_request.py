"""Base-first byte pins for request transforms and measurements."""

from __future__ import annotations

import hashlib
from collections.abc import Callable

import pytest

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.prompt_guard import detach_prompt_guard_messages
from elspeth.web.composer.context_budget import protected_reference_bytes
from elspeth.web.composer.context_budget_apply import message_wire_split, request_wire_bytes
from elspeth.web.composer.context_budget_history import request_anchor
from elspeth.web.composer.llm_response_parsing import _hash_and_measure_request, apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import _planner_request_message, _planner_request_size
from elspeth.web.composer.provider_context import capture_provider_context
from elspeth.web.composer.service import _reply_only_messages

from ._request_pin_inputs import request_inputs


def _wire(messages: list[dict], tools: list[dict] | None) -> bytes:
    return canonical_json({"messages": messages, "tools": tools}).encode()


def _cache(*, history_tail: bool, tools_present: bool | None) -> bytes:
    messages, tools = request_inputs(with_tools=tools_present)
    marked_messages, marked_tools = apply_anthropic_cache_markers(messages, tools, mark_history_tail=history_tail)
    return _wire(detach_prompt_guard_messages(marked_messages)[0], marked_tools)


def _hash(*, content: str | None = "reply", missing: bool = False, calls: bool | None = True, tools: bool | None = True) -> bytes:
    messages, definitions = request_inputs(content=content, content_missing=missing, tool_calls=calls, with_tools=tools)
    output = _hash_and_measure_request(detach_prompt_guard_messages(messages)[0], definitions)
    return canonical_json((output[0], output[1], output[2].message_bytes, output[2].tools_bytes, output[2].total_bytes)).encode()


def _budget(*, tools: bool | None = True) -> bytes:
    messages, definitions = request_inputs(with_tools=tools)
    split = message_wire_split(messages, definitions)
    return canonical_json((request_wire_bytes(messages, definitions), split.message_bytes, split.tools_bytes, split.total_bytes)).encode()


def _reference(*, trust: bool = True, partitioned: bool = False) -> bytes:
    messages, _ = request_inputs(trust=trust, reference_partition=partitioned)
    return str(protected_reference_bytes(messages, excluded_positions=frozenset() if partitioned else frozenset({4}))).encode()


def _anchor() -> bytes:
    messages, tools = request_inputs()
    anchor = request_anchor(calls=(), model="model", dialect=None, messages=messages, tools=tools, mutable_positions=frozenset({4}))
    return canonical_json((anchor.tokens, anchor.wire_bytes, anchor.shared_bytes, anchor.authored_bytes, anchor.reason)).encode()


def _planner() -> bytes:
    message = _planner_request_message({"intent": "make a graph", "current_state": {"nodes": []}})
    messages = [message]
    return canonical_json((detach_prompt_guard_messages(messages)[0], _planner_request_size(messages, []))).encode()


def _reply() -> bytes:
    messages, _ = request_inputs()
    quoted = _reply_only_messages(messages)
    return canonical_json(detach_prompt_guard_messages(quoted)[0]).encode()


def _private(*, tools: bool | None = True) -> bytes:
    messages, definitions = request_inputs(with_tools=tools)
    # The capture contract admits these text-only producer shapes directly.
    captured = capture_provider_context(messages=detach_prompt_guard_messages([*messages[:2], messages[-1]])[0], tools=definitions)
    return canonical_json((captured.disposition, captured.canonical, captured.reasons)).encode()


CASES: dict[str, Callable[[], bytes]] = {
    "01.cache.tail.tools": lambda: _cache(history_tail=True, tools_present=True),
    "01.cache.no_tail.empty_tools": lambda: _cache(history_tail=False, tools_present=False),
    "01.cache.no_tail.no_tools": lambda: _cache(history_tail=False, tools_present=None),
    "02.hash.string": _hash,
    "02.hash.null": lambda: _hash(content=None),
    "02.hash.missing": lambda: _hash(missing=True),
    "02.hash.empty_calls": lambda: _hash(calls=False),
    "02.hash.absent_calls": lambda: _hash(calls=None),
    "02.hash.empty_tools": lambda: _hash(tools=False),
    "02.hash.no_tools": lambda: _hash(tools=None),
    "03.budget.tools": _budget,
    "03.budget.empty_tools": lambda: _budget(tools=False),
    "03.budget.no_tools": lambda: _budget(tools=None),
    "04.reference": _reference,
    "04.reference.partition": lambda: _reference(partitioned=True),
    "04.reference.no_trust": lambda: _reference(trust=False),
    "05.anchor.no_previous": _anchor,
    "07.planner.request": _planner,
    "08.reply.quotation": _reply,
    "13.capture.tools": _private,
    "13.capture.empty_tools": lambda: _private(tools=False),
    "13.capture.no_tools": lambda: _private(tools=None),
}


EXPECTED: dict[str, str] = {
    "01.cache.tail.tools": "9ae486b5d7f80cb72e45fdaa2b77557fce1c647c609450c5094a29e5ff5f7678",
    "01.cache.no_tail.empty_tools": "c9bf0a4c2b7cc9713193038c1948bb8e9ee421fcf07ad07e0f4154eb4a016098",
    "01.cache.no_tail.no_tools": "c9bf0a4c2b7cc9713193038c1948bb8e9ee421fcf07ad07e0f4154eb4a016098",
    "02.hash.string": "01470f8c53cf190faa3c521db869ae0a71e8949cbcc319f5cd187504574cb4f4",
    "02.hash.null": "8327d4e76d1feb92448efba86fcc166b10d25a1e9913061eb05e388da2fb6fb0",
    "02.hash.missing": "aa36950309fa9d2697516d30601097175a34b363dbd278cb28f82065365ca8b4",
    "02.hash.empty_calls": "1b67d0568e7241fc13a8d05c2f3b81d342a1f9e16a249960639465856ec5025b",
    "02.hash.absent_calls": "b4d068528be2f03394c728bdb71b673a553afee8339fa1eb09d7eb876a993966",
    "02.hash.empty_tools": "6375712034fea147a09c6f58ab3821807e4d5a769a122092a5678bbb60833a02",
    "02.hash.no_tools": "c1e944a2d5402a689b90af53e798d4b4e963243be4751ea5851f5ec551438910",
    "03.budget.tools": "b9f4b8be9f700b9285e86ec8a73ca7749e4033443b469067cf41cd0d140a6f66",
    "03.budget.empty_tools": "51fe40c7971967392970eefa2e59e6ad7ce118e979e783943037cc7a79fbe7c5",
    "03.budget.no_tools": "b1533f5e2a9b957a41e28d370299675a0cb9fe937027b4ee74bd53c5ef4115ab",
    "04.reference": "79d6eaa2676189eb927f2e16a70091474078e2117c3fc607d35cdc6b591ef355",
    "04.reference.partition": "f57e5cb1f4532c008183057ecc94283801fcb5afe2d1c190e3dfd38c4da08042",
    "04.reference.no_trust": "5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9",
    "05.anchor.no_previous": "e82f02a10789df7ff70f436cad9422b9fecedfd17e094f7f7a7d09ddfa9f8843",
    "07.planner.request": "6b72f3f4978d59a4e6c44070814b2b9db955c58595c72f5ae3da6040a4eb5354",
    "08.reply.quotation": "da720397b7c59c502debf9adf9cd17bd64d0ca58238462cc2567e22af371233a",
    "13.capture.tools": "e01a2843195260ac7569bca58b15ebd77df95376a04cac34553573c39fb98256",
    "13.capture.empty_tools": "f19b715c249101351cac89c23b10e698c68e735c0f109a5a9b8a588149504ad9",
    "13.capture.no_tools": "bac781294f8e2ea574a2ae70b111c33278ef47618f0a04f4fe9bb26a1d0f68e2",
}

BUDGET_WIRE_BYTES = {"03.budget.tools": 603, "03.budget.empty_tools": 523, "03.budget.no_tools": 523}


@pytest.mark.parametrize("case_id", CASES)
def test_request_bytes(case_id: str) -> None:
    actual = CASES[case_id]()
    assert hashlib.sha256(actual).hexdigest() == EXPECTED[case_id]
    if case_id in BUDGET_WIRE_BYTES:
        messages, definitions = request_inputs(
            with_tools={"03.budget.tools": True, "03.budget.empty_tools": False, "03.budget.no_tools": None}[case_id]
        )
        assert request_wire_bytes(messages, definitions) == BUDGET_WIRE_BYTES[case_id]
    if case_id == "04.reference":
        assert int(actual) == 162
    if case_id == "04.reference.partition":
        assert int(actual) == 169
    if case_id == "04.reference.no_trust":
        assert int(actual) == 0
