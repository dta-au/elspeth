"""Base-first runtime message wire and audit pins."""

from __future__ import annotations

import hashlib
from collections.abc import Callable

import pytest

from elspeth.contracts.call_data import LLMCallRequest
from elspeth.contracts.chat_parts import audit_messages, wire_messages
from elspeth.contracts.hashing import canonical_json

from ..web.composer._request_pin_inputs import runtime_inputs


def _runtime(*, image: bool, optional_fields: bool = False) -> bytes:
    messages = runtime_inputs()
    if not image:
        messages = messages[:1]
    wire = wire_messages(messages)
    audit = audit_messages(messages)
    request = LLMCallRequest(
        model="model",
        messages=audit,
        temperature=0.25 if optional_fields else None,
        provider="test",
        max_tokens=8 if optional_fields else None,
    ).to_dict()
    assert list(request) == (
        ["model", "messages", "temperature", "provider", "max_tokens"] if optional_fields else ["model", "messages", "provider"]
    )
    assert [list(message) for message in wire] == [["role", "content"] for _ in wire]
    assert [list(message) for message in audit] == [["role", "content"] for _ in audit]
    return canonical_json((wire, audit, request)).encode()


CASES: dict[str, Callable[[], bytes]] = {
    "15.runtime.image": lambda: _runtime(image=True),
    "15.runtime.text": lambda: _runtime(image=False),
    "15.runtime.optional_fields": lambda: _runtime(image=True, optional_fields=True),
}


EXPECTED: dict[str, str] = {
    "15.runtime.image": "8216b0be46b0a51253d23474244fc0140be923090b6e7bfeea5a609c9b4a8a03",
    "15.runtime.text": "72dac692395988ccfae365fa83b7fc7264b445293c7211b68a120af57ee82f2b",
    "15.runtime.optional_fields": "9a3556531193e9da631e62d6dd4b645a50acd4f4e9de6a7d755b4bf64641d529",
}


@pytest.mark.parametrize("case_id", CASES)
def test_request_bytes(case_id: str) -> None:
    assert hashlib.sha256(CASES[case_id]()).hexdigest() == EXPECTED[case_id]
