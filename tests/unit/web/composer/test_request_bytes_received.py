"""Base-first pins for the two raw received-response readers (O02)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ConfigDict

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.composer.private_diagnostic_facts import capture_received_response


class _Extra(BaseModel):
    model_config = ConfigDict(extra="allow")


def _response(kind: str, state: str) -> object:
    # The same content/calls presence state travels through three foreign
    # object representations. The extra fields exercise pydantic's overflow.
    fields: dict[str, object] = {}
    if state != "missing":
        fields["content"] = None if state == "null" else "ok" if state == "valid" else 7
        fields["tool_calls"] = (
            None
            if state == "null"
            else [{"id": "call-1", "type": "function", "function": {"name": "inspect", "arguments": '{"x":1}'}}]
            if state == "valid"
            else "invalid-calls"
        )
    if kind == "dict":
        return {"model": "test/model", "choices": [{"message": {"role": "assistant", **fields}}]}
    if kind == "pydantic":
        return _Extra(model="test/model", choices=[_Extra(message=_Extra(role="assistant", **fields))])

    from litellm.types.utils import Message, ModelResponse

    message = Message(role="assistant", content=None, tool_calls=None)
    response = ModelResponse(id="pin-response", model="test/model", choices=[{"message": message}])
    received = response.choices[0].message
    if state == "missing":
        received.__dict__.pop("content", None)
        received.__dict__.pop("tool_calls", None)
    elif state == "invalid":
        # A provider object can be corrupted after LiteLLM construction.
        received.__dict__["content"] = 7
        received.__dict__["tool_calls"] = "invalid-calls"
    elif state == "valid":
        received.__dict__.update(fields)
    return response


def _capture(kind: str, state: str) -> bytes:
    records = capture_received_response(_response(kind, state), namespace="pin", ordinal=2, known_tools=frozenset({"inspect"}))
    if state == "valid" and kind in ("litellm", "dict"):
        assert len(records) == 1 and records[0].tool_name == "inspect" and records[0].arguments_canonical == '{"x":1}'
    else:
        assert len(records) == 1 and records[0].tool_name == "composer_response_summary"
    # result_canonical is producer-owned JSON; the surrounding tuple is test framing.
    return canonical_json(
        tuple((r.evidence_id, r.tool_call_id, r.tool_name, r.arguments_canonical, r.result_canonical, r.raw_arguments) for r in records)
    ).encode()


def _call(kind: str, state: str) -> bytes:
    with patch("elspeth.web.composer.llm_response_parsing.time.monotonic_ns", return_value=2_000_000_000):
        record = build_llm_call_record(
            model_requested="test/model",
            messages=[{"role": "user", "content": "diagnose"}],
            tools=None,
            status=ComposerLLMCallStatus.SUCCESS,
            started_at=datetime(2020, 1, 1, tzinfo=UTC),
            started_ns=1_000_000_000,
            temperature=None,
            seed=None,
            response=_response(kind, state),
        )
    return canonical_json(record.to_dict()).encode()


CASES: dict[str, Callable[[], bytes]] = {
    f"O02.{reader}.{kind}.{state}": (
        lambda reader=reader, kind=kind, state=state: (_capture if reader == "capture" else _call)(kind, state)
    )
    for reader in ("capture", "call")
    for kind in ("litellm", "pydantic", "dict")
    for state in ("missing", "null", "invalid", "valid")
}

EXPECTED: dict[str, str] = {
    "O02.capture.litellm.missing": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.litellm.null": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.litellm.invalid": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.litellm.valid": "014bf734a7c332dc77ee8e5bfff706ffcfa24de53adf2804e334d40afcf9b25f",
    "O02.capture.pydantic.missing": "25b7c7f60e7e6df432566116a864a813f3d5c76482458e8c145550af162cd85a",
    "O02.capture.pydantic.null": "25b7c7f60e7e6df432566116a864a813f3d5c76482458e8c145550af162cd85a",
    "O02.capture.pydantic.invalid": "25b7c7f60e7e6df432566116a864a813f3d5c76482458e8c145550af162cd85a",
    "O02.capture.pydantic.valid": "25b7c7f60e7e6df432566116a864a813f3d5c76482458e8c145550af162cd85a",
    "O02.capture.dict.missing": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.dict.null": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.dict.invalid": "e14a623b39782b99958c31b6e52a7e982889785ca22016fd0a36c078f76f43dd",
    "O02.capture.dict.valid": "014bf734a7c332dc77ee8e5bfff706ffcfa24de53adf2804e334d40afcf9b25f",
    "O02.call.litellm.missing": "49b3ba5c9527c5c2727c8d6a303286c35c795b446879922abfbc54a7a8122542",
    "O02.call.litellm.null": "49b3ba5c9527c5c2727c8d6a303286c35c795b446879922abfbc54a7a8122542",
    "O02.call.litellm.invalid": "49b3ba5c9527c5c2727c8d6a303286c35c795b446879922abfbc54a7a8122542",
    "O02.call.litellm.valid": "49b3ba5c9527c5c2727c8d6a303286c35c795b446879922abfbc54a7a8122542",
    "O02.call.pydantic.missing": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.pydantic.null": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.pydantic.invalid": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.pydantic.valid": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.dict.missing": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.dict.null": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.dict.invalid": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
    "O02.call.dict.valid": "f285aad9cd17acac3908f9f77fcf4be867cc89b5b46c63ab36846561879bb867",
}


@pytest.mark.parametrize("case_id", CASES)
def test_received_record_bytes(case_id: str) -> None:
    observed = hashlib.sha256(CASES[case_id]()).hexdigest()
    assert observed == EXPECTED[case_id], f"{case_id} observed {observed}"
