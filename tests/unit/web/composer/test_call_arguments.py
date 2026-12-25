"""The records of ``call_arguments``: who can make them, and the exact forms they write.

The expected texts are stored data. They are written out here, so that a
change to one of them is a decision and not a side effect.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

import elspeth
from elspeth.contracts.composer_audit import ComposerToolInvocation, ToolArgumentErrorCategory
from elspeth.contracts.composer_messages import AssistantMessage, ComposerMessage, ToolCallRecord
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze
from elspeth.web.composer._compose_loop_carriers import _AdmittedAssistantMessage, _AdmittedToolCall, _AdmittedToolFunction, _ToolOutcome
from elspeth.web.composer.audit import begin_dispatch, begin_dispatch_or_arg_error, finish_arg_error
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.call_arguments import (
    CustodySafeArguments,
    DispatchArguments,
    InvalidCallArguments,
    NonObjectCallArguments,
    RecordedArguments,
    RedactedToolArguments,
    RefusedCallArguments,
    RefusedWireArguments,
    TranscriptArguments,
    TurnCallArguments,
    UndecodedCallText,
)
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.tool_batch import _BatchAssistant, _replace_llm_tool_call_arguments, _undispatched_field_count
from elspeth.web.composer.tools.wire_projection import ToolContractDialect
from elspeth.web.composer.turn_audit import persist_turn_audit
from elspeth_lints.core.ast_walker import iter_python_files

_MARKER = "[redacted inline content held for custody]"
_PIPELINE = {
    "source": {
        "plugin": "csv",
        "options": {"path": "a.csv"},
        "on_success": "rows",
        "on_validation_failure": "discard",
        "inline_blob": {"filename": "f.csv", "mime_type": "text/csv", "content": "INLINE_CANARY"},
    },
    "nodes": [],
    "edges": [],
    "outputs": [{"sink_name": "rows", "plugin": "json", "options": {}, "on_write_failure": "discard"}],
}


@pytest.mark.parametrize("cls", [CustodySafeArguments, RedactedToolArguments, RecordedArguments])
def test_only_a_named_constructor_makes_held_arguments(cls: Callable[..., Any]) -> None:
    with pytest.raises(AuditIntegrityError, match="named constructors"):
        cls(object(), {"a": 1})
    made = CustodySafeArguments.of_call("set_metadata", {"a": 1})
    with pytest.raises(TypeError):
        dataclasses.replace(made, value={"a": 2})


def test_the_seal_and_the_special_constructors_stay_where_they_belong() -> None:
    """Each preparation has one place that can vouch for it."""
    package = Path(elspeth.__file__).parent
    seal_users: set[str] = set()
    calls: Counter[tuple[str, str]] = Counter()
    for path in iter_python_files(package):
        text = path.read_text(encoding="utf-8")
        if "call_arguments" not in text and path.name != "call_arguments.py":
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom) and node.module == "elspeth.web.composer.call_arguments":
                if any(alias.name in ("_SEAL", "_HeldArguments", "*") for alias in node.names):
                    seal_users.add(path.name)
            elif isinstance(node, ast.Attribute) and node.attr in ("of_rewritten", "of_stored_proposal", "of_checked_record", "_SEAL"):
                calls[(path.name, ast.unparse(node))] += 1
    assert seal_users == set()
    assert calls == {
        ("pipeline_custody.py", "CustodySafeArguments.of_rewritten"): 1,
        ("pipeline_commit.py", "CustodySafeArguments.of_stored_proposal"): 1,
        ("pipeline_commit.py", "ReviewedPipelineArguments.of_stored_proposal"): 1,
        ("audit_storage.py", "RecordedArguments.of_checked_record"): 3,
    }


@pytest.mark.parametrize("frozen", [False, True])
def test_custody_safe_arguments_hold_no_inline_content(frozen: bool) -> None:
    """A frozen call is projected exactly like a plain one."""
    safe = CustodySafeArguments.of_call("set_pipeline", deep_freeze(_PIPELINE) if frozen else _PIPELINE)
    assert "INLINE_CANARY" not in json.dumps(safe.to_wire())
    assert safe.to_wire()["source"]["inline_blob"] == _MARKER
    assert list(safe.to_wire()["source"]) == list(_PIPELINE["source"])
    assert "INLINE_CANARY" not in repr(safe)


def test_inline_content_is_marked_at_every_depth() -> None:
    held = {"filename": "p.txt", "mime_type": "text/plain", "content": "INLINE_CANARY"}
    draft = {"nodes": [{"options": {"queries": [{"template": {"inline_blob": held}}], "prompt_template": {"inline_blob": held}}}]}
    safe = CustodySafeArguments.of_call("set_pipeline", draft).to_wire()
    assert safe == {
        "nodes": [{"options": {"queries": [{"template": {"inline_blob": _MARKER}}], "prompt_template": {"inline_blob": _MARKER}}}]
    }
    assert draft["nodes"][0]["options"]["prompt_template"] == {"inline_blob": held}


def test_a_rewritten_draft_with_inline_content_is_not_custody_safe() -> None:
    draft: dict[str, Any] = {
        "source": {"blob_id": "b", "inline_blob": None},
        "nodes": [{"options": {"prompt_template": {"mode": "inline_content"}}}],
    }
    assert CustodySafeArguments.of_rewritten(draft).to_wire() == draft
    draft["nodes"][0]["options"]["prompt_template"] = {"inline_blob": {}}
    with pytest.raises(AuditIntegrityError, match="left an inline_blob"):
        CustodySafeArguments.of_rewritten(draft)
    with pytest.raises(AuditIntegrityError, match="plain JSON object"):
        CustodySafeArguments.of_rewritten(MappingProxyType(draft))


def test_held_arguments_do_not_follow_later_changes() -> None:
    received = {"patch": {"name": "first"}}
    safe = CustodySafeArguments.of_call("set_metadata", received)
    received["patch"]["name"] = "second"
    copy = safe.to_wire()
    copy["patch"]["name"] = "third"
    assert safe.to_wire() == {"patch": {"name": "first"}}


@pytest.mark.parametrize(
    ("arguments", "canonical", "binds_authority"),
    [
        (RefusedCallArguments(), '{"_redaction_status":"tool_not_offered"}', True),
        (
            InvalidCallArguments(error_class="ToolArgumentError"),
            '{"_redaction_status":"invalid_tool_arguments","error_class":"ToolArgumentError"}',
            True,
        ),
        (UndecodedCallText("{bad"), '{"_truncated":false,"_unparseable_arguments":"{bad"}', False),
        (UndecodedCallText("x" * 4096), '{"_truncated":false,"_unparseable_arguments":"' + "x" * 4096 + '"}', False),
        (UndecodedCallText("x" * 4097), '{"_truncated":true,"_unparseable_arguments":"' + "x" * 4096 + '"}', False),
        (NonObjectCallArguments([1, {"b": 2, "a": [None]}]), '{"_decoded_non_object":[1,{"a":[null],"b":2}]}', True),
        (NonObjectCallArguments(None), '{"_decoded_non_object":null}', True),
        (RefusedWireArguments(3), '{"_invalid_wire_arguments":true,"field_count":3}', True),
        (CustodySafeArguments.of_call("set_metadata", {"b": 1, "a": 2}), '{"a":2,"b":1}', True),
    ],
)
@pytest.mark.parametrize("tool_name", ["set_pipeline", "set_metadata"])
def test_audit_text_of_every_form(tool_name: str, arguments: DispatchArguments, canonical: str, binds_authority: bool) -> None:
    """Only ``set_pipeline`` has an authority binding, and undecoded text never has one."""
    audit, refusal = begin_dispatch_or_arg_error("id", tool_name, arguments, version_before=1, actor="t")
    assert refusal is None
    assert audit.arguments_canonical == canonical
    expected = canonical if tool_name == "set_pipeline" and binds_authority else None
    assert audit.authority_arguments_canonical == expected
    assert (audit.authority_arguments_hash == audit.arguments_hash) is (expected is not None)


@pytest.mark.parametrize(
    ("arguments", "canonical"),
    [
        (
            CustodySafeArguments.of_call("set_metadata", {"b": float("nan"), "a": 1}),
            '{"_canonicalization_error":"ValueError","_payload_keys":["a","b"]}',
        ),
        (NonObjectCallArguments([float("nan")]), '{"_canonicalization_error":"ValueError","_payload_keys":["_decoded_non_object"]}'),
        (
            UndecodedCallText("\ud800"),
            '{"_canonicalization_detail":"input contains non-UTF-8 codepoints","_canonicalization_error":"CanonicalizationError"}',
        ),
    ],
)
@pytest.mark.parametrize("tool_name", ["set_pipeline", "set_metadata"])
def test_audit_text_of_arguments_without_a_canonical_form(tool_name: str, arguments: DispatchArguments, canonical: str) -> None:
    audit, refusal = begin_dispatch_or_arg_error("id", tool_name, arguments, version_before=1, actor="t")
    assert refusal is not None
    assert audit.arguments_canonical == canonical
    assert audit.authority_arguments_canonical is None
    assert audit.authority_arguments_hash is None


@pytest.mark.parametrize("dialect", list(ToolContractDialect), ids=[member.value for member in ToolContractDialect])
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        ("set_metadata", RefusedCallArguments(), '{"_redaction_status":"tool_not_offered"}'),
        ("set_pipeline", RefusedCallArguments(), '{"pipeline":{"_redaction_status":"tool_not_offered"}}'),
        (
            "set_pipeline",
            InvalidCallArguments(error_class="JsonBoundaryError"),
            '{"pipeline":{"_redaction_status":"invalid_tool_arguments","error_class":"JsonBoundaryError"}}',
        ),
        ("set_metadata", CustodySafeArguments.of_call("set_metadata", {"b": {"z": 1, "y": 2}, "a": 0}), '{"b":{"z":1,"y":2},"a":0}'),
        (
            "set_pipeline",
            CustodySafeArguments.of_call("set_pipeline", {"source": {"plugin": "csv", "inline_blob": {"content": "x"}}, "nodes": []}),
            '{"pipeline":{"source":{"plugin":"csv","inline_blob":"' + _MARKER + '"},"nodes":[]}}',
        ),
    ],
)
def test_transcript_text_of_every_form(dialect: ToolContractDialect, tool_name: str, arguments: TranscriptArguments, expected: str) -> None:
    assistant = AssistantMessage(content=None, tool_calls=(ToolCallRecord("call", tool_name, "{}"),))
    messages: list[ComposerMessage] = [assistant]
    active = _replace_llm_tool_call_arguments(
        messages,
        active=_BatchAssistant(0, assistant, None),
        call_index=0,
        tool_name=tool_name,
        tool_call_id="call",
        arguments=arguments,
        dialect=dialect,
    )
    assert active.message.tool_calls
    assert active.message.tool_calls[0].arguments == expected


@pytest.mark.parametrize(
    ("tool_name", "raw", "kept", "error_class", "category", "crash", "expected"),
    [
        (
            "set_pipeline",
            "{}",
            RefusedCallArguments(),
            "ToolArgumentError",
            ToolArgumentErrorCategory.TOOL_NOT_OFFERED,
            False,
            '{"_redaction_status": "tool_not_offered"}',
        ),
        (
            "set_metadata",
            "{}",
            CustodySafeArguments.of_call("set_metadata", {"a": 1, "b": 2, "c": 3}),
            "CredentialMaterialRefused",
            ToolArgumentErrorCategory.SCHEMA_BOUND,
            False,
            '{"_redaction_status": "invalid_tool_arguments", "error_class": "<redacted-arg-error-class>", "field_count": 3}',
        ),
        (
            "set_metadata",
            "{}",
            CustodySafeArguments.of_call("set_metadata", {"patch": {"name": "NAME_CANARY"}}),
            "RuntimeError",
            None,
            True,
            '{"patch": "<metadata-patch:name>"}',
        ),
        (
            "set_pipeline",
            "{}",
            CustodySafeArguments.of_call("set_pipeline", {"a": 1, "b": 2}),
            "RuntimeError",
            None,
            True,
            '{"_redaction_status": "invalid_tool_arguments", "error_class": "RuntimeError", "field_count": 2}',
        ),
        (
            "no_such_tool",
            "{}",
            CustodySafeArguments.of_call("no_such_tool", {"a": 1}),
            "RuntimeError",
            None,
            True,
            '{"_redaction_status": "unknown_tool"}',
        ),
    ],
)
def test_stored_text_of_a_call_with_kept_arguments(
    tool_name: str,
    raw: str,
    kept: TurnCallArguments,
    error_class: str,
    category: ToolArgumentErrorCategory | None,
    crash: bool,
    expected: str,
) -> None:
    assert _stored_arguments(tool_name, raw, {"call": kept}, error_class, category, crash=crash) == expected


@pytest.mark.parametrize(
    ("raw", "error_class"),
    [("{", "JSONDecodeError"), ("[1]", "ToolArgumentError"), ('{"a": 1}', "ToolArgumentError")],
)
def test_a_call_without_kept_arguments_stores_no_field_count(raw: str, error_class: str) -> None:
    stored = _stored_arguments("set_metadata", raw, {}, error_class, ToolArgumentErrorCategory.SCHEMA_BOUND, crash=False)
    assert json.loads(stored) == {"_redaction_status": "invalid_tool_arguments", "error_class": error_class}


@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        ("set_metadata", CustodySafeArguments.of_call("set_metadata", {"patch": {"name": "a", "description": "b"}}), 1),
        ("list_sources", CustodySafeArguments.of_call("list_sources", {}), 0),
        ("set_pipeline", CustodySafeArguments.of_call("set_pipeline", _PIPELINE), len(_PIPELINE)),
        # A model can send the keys of our own form; they are its fields then.
        ("set_metadata", CustodySafeArguments.of_call("set_metadata", {"_redaction_status": "invalid_tool_arguments"}), 1),
        ("set_pipeline", InvalidCallArguments(error_class="ToolArgumentError", sent_field_count=3), 3),
        ("set_pipeline", InvalidCallArguments(error_class="ToolArgumentError", sent_field_count=0), 0),
        ("set_metadata", InvalidCallArguments(error_class="JsonBoundaryError"), None),
    ],
)
def test_both_stored_forms_count_what_the_model_sent(tool_name: str, arguments: TurnCallArguments, expected: int | None) -> None:
    invocation = _arg_error_invocation(tool_name, arguments)
    _content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    in_audit = json.loads(envelope["invocation"]["arguments_canonical"])
    in_turn = json.loads(
        _stored_arguments(tool_name, "{}", {"call": arguments}, "ToolArgumentError", ToolArgumentErrorCategory.SCHEMA_BOUND, crash=False)
    )
    assert in_audit == in_turn
    assert ("field_count" in in_turn, in_turn.get("field_count")) == (expected is not None, expected)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (UndecodedCallText("{bad"), None),
        (UndecodedCallText('{"a": 1}', sent_field_count=1), 1),
        (NonObjectCallArguments([]), None),
        (RefusedWireArguments(2), 2),
    ],
)
def test_the_audit_row_of_a_call_without_arguments_counts_what_was_sent(arguments: DispatchArguments, expected: int | None) -> None:
    _content, envelope = redacted_tool_invocation_content_and_envelope(_arg_error_invocation("set_metadata", arguments))
    stored = json.loads(envelope["invocation"]["arguments_canonical"])
    assert ("field_count" in stored, stored.get("field_count")) == (expected is not None, expected)
    assert "sent_field_count" not in envelope["invocation"]


def test_the_count_does_not_change_the_recorded_form() -> None:
    """The transcript replays this form, and its hash tells whether two refusals are the same."""
    plain = begin_dispatch("call", "set_pipeline", InvalidCallArguments(error_class="ToolArgumentError"), version_before=0, actor="test")
    counted = begin_dispatch(
        "call", "set_pipeline", InvalidCallArguments(error_class="ToolArgumentError", sent_field_count=4), version_before=0, actor="test"
    )
    assert (counted.arguments_canonical, counted.retry_hash) == (plain.arguments_canonical, plain.retry_hash)
    assert (plain.sent_field_count, counted.sent_field_count) == (None, 4)


@pytest.mark.parametrize(
    ("tool_name", "text", "dialect", "expected"),
    [
        ("set_metadata", '{"patch": {"name": "a"}}', ToolContractDialect.OPENAI_STRICT, 1),
        ("set_pipeline", '{"pipeline": {"source": {}, "nodes": [], "edges": []}}', ToolContractDialect.OPENAI_STRICT, 3),
        ("set_pipeline", '{"pipeline": {}, "extra": 1}', ToolContractDialect.OPENAI_STRICT, 2),
        ("list_sources", '{"_elspeth_no_arguments": true}', ToolContractDialect.OPENAI_STRICT, 0),
        ("set_pipeline", '{"source": {}, "nodes": []}', None, 2),
        ("set_metadata", "[1, 2]", ToolContractDialect.OPENAI_STRICT, None),
        ("set_metadata", "{", None, None),
    ],
)
def test_a_call_refused_with_its_batch_is_counted_without_its_wrapper(
    tool_name: str, text: str, dialect: ToolContractDialect | None, expected: int | None
) -> None:
    assert _undispatched_field_count(tool_name, text, dialect) == expected


def _arg_error_invocation(tool_name: str, arguments: DispatchArguments) -> ComposerToolInvocation:
    return finish_arg_error(
        begin_dispatch("call", tool_name, arguments, version_before=0, actor="test"),
        error_class="ToolArgumentError",
        error_category=ToolArgumentErrorCategory.SCHEMA_BOUND,
        error_message="message",
        error_payload={"error": "message"},
    )


def test_stored_pipeline_keeps_the_custody_marker() -> None:
    kept = CustodySafeArguments.of_call("set_pipeline", _PIPELINE)
    stored = _stored_arguments("set_pipeline", "{}", {"call": kept}, "RuntimeError", None, crash=True)
    assert json.loads(stored)["source"]["inline_blob"] == _MARKER
    assert "INLINE_CANARY" not in stored


def _stored_arguments(
    tool_name: str,
    raw: str,
    kept: dict[str, TurnCallArguments],
    error_class: str,
    category: ToolArgumentErrorCategory | None,
    *,
    crash: bool,
) -> str:
    call = _AdmittedToolCall("call", _AdmittedToolFunction(tool_name, raw))
    outcome = asyncio.run(
        persist_turn_audit(
            sessions_service=None,
            redaction_telemetry=NoopRedactionTelemetry(),
            tool_outcomes=(_ToolOutcome(call, None, error_class, category, "message", 0, 0),),
            decoded_args_by_call_id=kept,
            private_authorings=(),
            private_invocations=(),
            assistant_message=_AdmittedAssistantMessage(""),
            raw_assistant_content=None,
            assistant_tool_calls=(call,),
            crash_pending=crash,
            session_id=None,
            session_operation_context=None,
            current_state_id=None,
            persisted_tool_call_turn=False,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            assistant_row_uses_current_dispatch=True,
        )
    )
    text = outcome.redacted_assistant_tool_calls[0]["function"]["arguments"]
    assert type(text) is str
    return text
