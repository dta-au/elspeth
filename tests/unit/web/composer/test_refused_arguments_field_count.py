"""What ``field_count`` of a refused call says: how many arguments the model sent.

It is the number of the tool's own top-level arguments. The wrapper that the
wire form adds is taken off first. If the wrapper itself is refused, the object
counts as it was sent. Where no object was decoded there is nothing to count,
and the key is absent. The chat message and the audit row say the same.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.service import ComposerAvailability
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint
from tests.unit.web.composer.test_compose_loop_wire_decode import _persisted_assistant_entries, _Turn

_NONE = ToolContractDialect.NONE
_STRICT = ToolContractDialect.OPENAI_STRICT
_LONG = "100000000000000000000"


@pytest.fixture(autouse=True)
def _composer_that_ends_its_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    def available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="test")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", available)
    monkeypatch.setattr(AdvisorCheckpointOwner, "_run_advisor_checkpoint", _clean_advisor_checkpoint)


async def _stored_arguments(dialect: ToolContractDialect, tool: str, sent: str, *beside: tuple[str, str, str]) -> list[dict[str, Any]]:
    """The arguments of the refused call as the chat message and as the audit row hold them."""
    service, session_id, result = await _Turn(dialect, *beside, ("call_refused", tool, sent)).run()
    (invocation,) = [item for item in result.tool_invocations if item.tool_call_id == "call_refused"]
    assert invocation.status is ComposerToolStatus.ARG_ERROR
    _content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    message = _persisted_assistant_entries(service, session_id)["call_refused"]
    return [json.loads(message["function"]["arguments"]), json.loads(envelope["invocation"]["arguments_canonical"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dialect", "tool", "sent", "count"),
    [
        pytest.param(_NONE, "set_metadata", '{"a": 1}', 1, id="control-one-argument"),
        pytest.param(_NONE, "set_metadata", '{"patch": {"name": 5}, "b": 2, "c": 3}', 3, id="control-three-arguments"),
        pytest.param(_NONE, "set_metadata", "{}", 0, id="control-empty-object"),
        pytest.param(_NONE, "get_expression_grammar", '{"a": 1, "b": 2}', 2, id="control-tool-without-arguments"),
        pytest.param(_NONE, "set_metadata", f'{{"patch": {{"name": "n"}}, "b": 1, "c": {_LONG}}}', 3, id="no-canonical-form"),
        pytest.param(_NONE, "set_pipeline", '{"pipeline": {"nodes": 5, "edges": [], "outputs": []}}', 3, id="wrapper-taken-off"),
        pytest.param(
            _NONE,
            "set_pipeline",
            f'{{"pipeline": {{"nodes": [], "edges": [], "outputs": {_LONG}}}}}',
            3,
            id="no-canonical-form-in-the-wrapper",
        ),
        pytest.param(_NONE, "set_pipeline", '{"pipeline": 5, "b": 1, "c": 2}', 3, id="wrapper-refused"),
        pytest.param(_NONE, "set_pipeline", "{}", 0, id="wrapper-refused-empty-object"),
        pytest.param(_STRICT, "get_expression_grammar", "{}", 0, id="strict-marker-missing"),
        pytest.param(_STRICT, "get_expression_grammar", '{"a": 1, "b": 2, "c": 3}', 3, id="strict-marker-refused"),
    ],
)
async def test_the_count_is_the_number_of_arguments_that_the_model_sent(
    dialect: ToolContractDialect, tool: str, sent: str, count: int
) -> None:
    stored = await _stored_arguments(dialect, tool, sent)
    assert [arguments["field_count"] for arguments in stored] == [count, count]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sent",
    [
        pytest.param("[]", id="empty-array"),
        pytest.param("[1, 2, 3]", id="array"),
        pytest.param('"text"', id="text"),
        pytest.param("null", id="null"),
        pytest.param('{"a": 1', id="unreadable"),
        pytest.param('{"a": ' + "[" * 5000 + "]" * 5000 + "}", id="beyond-the-json-limits"),
    ],
)
async def test_without_an_object_there_is_no_count(sent: str) -> None:
    stored = await _stored_arguments(_NONE, "set_metadata", sent)
    assert [arguments["_redaction_status"] for arguments in stored] == ["invalid_tool_arguments"] * 2
    assert ["field_count" in arguments for arguments in stored] == [False, False]


_GIVES_UP = json.dumps({"trigger": "cannot_complete", "problem_summary": "No input.", "recent_errors": [], "attempted_actions": []})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "sent", "count"),
    [
        pytest.param("set_metadata", '{"patch": {"name": "n"}}', 1, id="one-argument"),
        pytest.param("set_pipeline", '{"pipeline": {"nodes": [], "edges": [], "outputs": []}}', 3, id="wrapper-taken-off"),
        pytest.param("set_pipeline", '{"pipeline": 5, "b": 1, "c": 2}', 3, id="wrapper-refused"),
        pytest.param("set_metadata", "[1, 2, 3]", None, id="no-object"),
        pytest.param("set_metadata", '{"a": 1', None, id="unreadable"),
    ],
)
async def test_a_call_that_is_refused_with_its_batch_keeps_its_own_count(tool: str, sent: str, count: int | None) -> None:
    """A call beside ``cannot_complete`` is refused before its arguments are read. The count is still the model's."""
    stored = await _stored_arguments(_NONE, tool, sent, ("call_gives_up", "request_advisor_hint", _GIVES_UP))
    assert [arguments.get("field_count") for arguments in stored] == [count, count]
    assert ["field_count" in arguments for arguments in stored] == [count is not None] * 2
