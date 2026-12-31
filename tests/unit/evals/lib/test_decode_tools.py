"""Unit tests for evals/lib/decode_tools.py.

Exercises decode_tool_sequence against a temporary SQLite fixture that
mirrors the real chat_messages schema and envelope shapes (audit, llm_call_audit,
no envelope).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from evals.lib.decode_tools import _main, decode_tool_sequence

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.audit import finish_cancelled, finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.stored_tool_invocation import EarlierReleaseStoredToolInvocationError, StoredToolInvocationEnvelope
from tests.helpers.tool_calls import begin_dispatch

_SCHEMA = """
CREATE TABLE chat_messages (
    id VARCHAR NOT NULL,
    session_id VARCHAR NOT NULL,
    role VARCHAR NOT NULL,
    content TEXT NOT NULL,
    raw_content TEXT,
    tool_calls JSON,
    sequence_no INTEGER NOT NULL,
    writer_principal VARCHAR NOT NULL,
    composition_state_id VARCHAR,
    tool_call_id VARCHAR,
    parent_assistant_id VARCHAR,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
"""


def _pipeline_record(*, node_count: int = 1) -> tuple[str, StoredToolInvocationEnvelope]:
    nodes = [
        {"id": f"fetch{i}", "node_type": "transform", "input": "rows", "plugin": "passthrough", "options": {}} for i in range(node_count)
    ]
    args = {"sources": {}, "nodes": nodes, "edges": [], "outputs": []}
    dispatch = begin_dispatch("call_set_pipeline", "set_pipeline", args, version_before=1, actor="composer")
    result = {
        "success": True,
        "validation": {
            "is_valid": True,
            "errors": [],
            "warnings": [],
            "suggestions": [],
            "semantic_contracts": [],
            "graph_repair_suggestions": [],
        },
        "affected_nodes": [node["id"] for node in nodes],
        "version": 2,
    }
    return redacted_tool_invocation_content_and_envelope(finish_success(dispatch, result_payload=result, version_after=2))


def _llm_call_audit_envelope() -> str:
    return json.dumps([{"_kind": "llm_call_audit", "call": {"status": "success", "tokens_in": 100}}])


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "sessions.db"
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    # Fixture rows mirror the rev-4 chat_messages columns:
    # (id, session_id, role, content, raw_content, tool_calls, sequence_no,
    #  writer_principal, tool_call_id, parent_assistant_id, created_at).
    # Tool rows in this fixture are role="tool" with a parented tool_call_id
    # (the existing audit-envelope path that already exercised the decoder);
    # the standalone llm_call_audit envelope row uses role="audit" because
    # rev-4 routes LLM-call audit sidecars through the new internal-only
    # role rather than role="tool".
    content, envelope = _pipeline_record()
    rows = [
        # User opens
        ("u1", "S1", "user", "please build me a pipeline", None, None, 1, "route_user_message", None, None, "2026-05-06 00:00:00"),
        # Tool call result row carrying an audit envelope (set_pipeline #1).
        # In rev-4 storage this would have role="tool" with a real assistant
        # parent; the decoder doesn't read parent_assistant_id, so the linkage
        # column values are illustrative.
        (
            "t1",
            "S1",
            "tool",
            content,
            None,
            json.dumps([envelope]),
            2,
            "compose_loop",
            "call_set_pipeline",
            "a1-parent",
            "2026-05-06 00:00:05",
        ),
        # Standalone llm_call_audit envelope row — rev-4 stores these as
        # role="audit" (no parent assistant) so the parent-CHECK biconditional
        # is satisfied.
        (
            "t2",
            "S1",
            "audit",
            '{"_kind": "llm_call_audit"}',
            None,
            _llm_call_audit_envelope(),
            3,
            "compose_loop",
            None,
            None,
            "2026-05-06 00:00:06",
        ),
        # Final assistant turn
        ("a1", "S1", "assistant", "I'm stuck.", None, None, 4, "compose_loop", None, None, "2026-05-06 00:00:10"),
        # Decoy row in a different session — must not appear in output
        (
            "u2",
            "S2",
            "user",
            "different session",
            None,
            None,
            1,
            "route_user_message",
            None,
            None,
            "2026-05-07 00:00:00",
        ),
    ]
    conn.executemany(
        "INSERT INTO chat_messages (id, session_id, role, content, raw_content, tool_calls, sequence_no, writer_principal, tool_call_id, parent_assistant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def test_decode_tool_sequence_returns_ordered_rows_for_session(db_path: Path) -> None:
    sequence = decode_tool_sequence(str(db_path), "S1")

    # Rev-4: the standalone LLM-call audit envelope row is role="audit"
    # (rather than role="tool" pre-cutover).
    assert [entry["role"] for entry in sequence] == ["user", "tool", "audit", "assistant"]
    assert [entry["ts"] for entry in sequence] == [
        "2026-05-06 00:00:00",
        "2026-05-06 00:00:05",
        "2026-05-06 00:00:06",
        "2026-05-06 00:00:10",
    ]


def _stored_envelope(db_path: Path) -> dict[str, object]:
    with closing(sqlite3.connect(db_path)) as conn:
        (raw,) = conn.execute("SELECT tool_calls FROM chat_messages WHERE id = 't1'").fetchone()
    (envelope,) = json.loads(raw)
    assert isinstance(envelope, dict)
    return envelope


def _replace_envelope(db_path: Path, envelope: dict[str, object]) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = 't1'", (json.dumps([envelope]),))


def test_audit_envelope_extracts_tool_name_and_arguments(db_path: Path) -> None:
    sequence = decode_tool_sequence(str(db_path), "S1")
    audit_row = sequence[1]

    payload = _stored_envelope(db_path)["invocation"]
    assert isinstance(payload, dict)
    assert payload["display_result_variant"] == payload["result_variant"] == "completed"
    assert json.loads(payload["result_canonical"])["success"] is True
    assert audit_row["tool_name"] == "set_pipeline"
    arguments = json.loads(payload["arguments_canonical"])
    assert arguments["nodes"][0]["id"] == "fetch0"
    assert audit_row["arguments_canonical"] == arguments
    assert audit_row["result_summary"] == payload["result_canonical"]


@pytest.mark.parametrize("cancelled", [False, True], ids=["refusal", "no-result"])
def test_standalone_invocation_preserves_canonical_result_or_absence(db_path: Path, cancelled: bool) -> None:
    args = {"plugin_type": "source", "name": "csv"}
    dispatch = begin_dispatch("standalone", "get_plugin_schema", args, version_before=1, actor="composer")
    if cancelled:
        invocation = finish_cancelled(dispatch, exc=asyncio.CancelledError())
    else:
        refusal = {"success": False, "data": {"error": "Invalid options for source"}}
        invocation = finish_success(dispatch, result_payload=refusal, version_after=1)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    payload = envelope["invocation"]
    if cancelled:
        assert content and payload["result_canonical"] is None and "result_variant" not in payload
        assert payload["display_result_variant"] == "substitution"
    else:
        assert payload["result_canonical"] == content
        assert json.loads(content)["success"] is False
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET content = ?, tool_calls = ? WHERE id = 't2'", (content, json.dumps([envelope])))

    row = decode_tool_sequence(str(db_path), "S1")[2]
    assert row["role"] == "audit"
    assert row["tool_name"] == "get_plugin_schema"
    assert row["arguments_canonical"] == args
    assert row["result_summary"] == payload["result_canonical"]


@pytest.mark.parametrize("bad_hash", [False, True])
def test_decode_refuses_earlier_release_before_hash_validation(db_path: Path, bad_hash: bool) -> None:
    envelope = _stored_envelope(db_path)
    payload = envelope["invocation"]
    assert isinstance(payload, dict)
    del payload["display_result_variant"], payload["result_variant"]
    if bad_hash:
        payload["arguments_hash"] = "0" * 64
    _replace_envelope(db_path, envelope)
    with pytest.raises(EarlierReleaseStoredToolInvocationError):
        decode_tool_sequence(str(db_path), "S1")


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("arguments_canonical", "{}", "canonical binding"),
        ("result_canonical", "{}", "canonical binding"),
        ("display_result_variant", "substitution", "invalid stored result variant"),
        ("result_variant", "argument_error", "invalid stored result variant"),
        ("version_before", True, "version_before"),
        ("tool_name", 42, "tool_name"),
    ],
)
def test_decode_refuses_corrupt_invocation(db_path: Path, field: str, value: object, reason: str) -> None:
    envelope = _stored_envelope(db_path)
    payload = envelope["invocation"]
    assert isinstance(payload, dict)
    payload[field] = value
    _replace_envelope(db_path, envelope)
    with pytest.raises(AuditIntegrityError, match=reason):
        decode_tool_sequence(str(db_path), "S1")


def test_decode_refuses_partial_invocation(db_path: Path) -> None:
    envelope = _stored_envelope(db_path)
    payload = envelope["invocation"]
    assert isinstance(payload, dict)
    del payload["latency_ms"]
    _replace_envelope(db_path, envelope)
    with pytest.raises(AuditIntegrityError, match="latency_ms"):
        decode_tool_sequence(str(db_path), "S1")


def test_decode_refuses_malformed_audit_envelope(db_path: Path) -> None:
    _replace_envelope(db_path, {"_kind": "audit", "invocation": None})
    with pytest.raises(AuditIntegrityError, match="invocation is malformed"):
        decode_tool_sequence(str(db_path), "S1")


def test_decode_preserves_unrelated_multi_call_assistant_row(db_path: Path) -> None:
    calls = [{"id": identifier, "type": "function", "function": {"name": "list_sources", "arguments": "{}"}} for identifier in ("a", "b")]
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = 'a1'", (json.dumps(calls),))
    row = decode_tool_sequence(str(db_path), "S1")[-1]
    assert row["role"] == "assistant"
    assert row["tool_name"] is row["arguments_canonical"] is row["result_summary"] is None


@pytest.mark.parametrize("raw", ["[]", "{", '{"k":1,"k":2}'])
def test_decode_refuses_invalid_arguments_even_when_hash_matches(db_path: Path, raw: str) -> None:
    envelope = _stored_envelope(db_path)
    payload = envelope["invocation"]
    assert isinstance(payload, dict)
    payload["arguments_canonical"] = raw
    payload["arguments_hash"] = sha256(raw.encode()).hexdigest()
    _replace_envelope(db_path, envelope)
    with pytest.raises(AuditIntegrityError, match="arguments"):
        decode_tool_sequence(str(db_path), "S1")


def test_decode_refuses_misplaced_invocation_after_visible_companion(db_path: Path) -> None:
    envelope = _stored_envelope(db_path)
    calls = [{"_kind": "composer_visible_tool_event"}, envelope]
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = 't1'", (json.dumps(calls),))
    with pytest.raises(AuditIntegrityError, match="companion"):
        decode_tool_sequence(str(db_path), "S1")


def test_decode_refuses_multiple_invocations_on_one_row(db_path: Path) -> None:
    envelope = _stored_envelope(db_path)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = 't1'", (json.dumps([envelope, envelope]),))
    with pytest.raises(AuditIntegrityError, match="multiple"):
        decode_tool_sequence(str(db_path), "S1")


@pytest.mark.parametrize("raw", ['{"_kind":"audit"}', '["unreadable"]', "invalid-json", '[{"_kind":"audit","_kind":"other"}]'])
def test_decode_refuses_malformed_tool_calls(db_path: Path, raw: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = 't1'", (raw,))
    with pytest.raises(AuditIntegrityError, match="tool_calls"):
        decode_tool_sequence(str(db_path), "S1")


@pytest.mark.parametrize("earlier_release", [True, False])
def test_cli_refuses_without_echoing_values_or_partial_output(
    db_path: Path, capsys: pytest.CaptureFixture[str], earlier_release: bool
) -> None:
    envelope = _stored_envelope(db_path)
    payload = envelope["invocation"]
    assert isinstance(payload, dict)
    payload["status"] = "do-not-print" * 100
    if earlier_release:
        del payload["display_result_variant"]
    _replace_envelope(db_path, envelope)
    assert _main([str(db_path), "S1"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    reason = "earlier release" if earlier_release else "malformed"
    assert reason in captured.err
    assert "do-not-print" not in captured.err and len(captured.err) < 150


def test_llm_call_audit_envelope_yields_no_tool_name(db_path: Path) -> None:
    """Non-audit envelopes appear as chronological no-ops (tool_name=None)."""
    sequence = decode_tool_sequence(str(db_path), "S1")
    llm_audit_row = sequence[2]

    assert llm_audit_row["role"] == "audit"
    assert llm_audit_row["tool_name"] is None
    assert llm_audit_row["arguments_canonical"] is None
    assert llm_audit_row["result_summary"] is None


def test_no_envelope_rows_yield_no_tool_name(db_path: Path) -> None:
    sequence = decode_tool_sequence(str(db_path), "S1")
    user_row = sequence[0]
    assistant_row = sequence[3]

    for row in (user_row, assistant_row):
        assert row["tool_name"] is None
        assert row["arguments_canonical"] is None
        assert row["result_summary"] is None


def test_other_session_rows_excluded(db_path: Path) -> None:
    sequence = decode_tool_sequence(str(db_path), "S1")
    # The S2 decoy row must not appear in S1's sequence.
    assert all(entry["ts"] != "2026-05-07 00:00:00" for entry in sequence)
    assert len(sequence) == 4


def test_missing_db_path_crashes_loud(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="sessions DB not found"):
        decode_tool_sequence(str(tmp_path / "nonexistent.db"), "anything")


def test_missing_session_crashes_loud(db_path: Path) -> None:
    with pytest.raises(ValueError, match="no chat_messages rows for session"):
        decode_tool_sequence(str(db_path), "session-that-does-not-exist")


def test_result_summary_truncates_above_300_chars(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    content, envelope = _pipeline_record(node_count=32)
    assert len(content) > 300
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO chat_messages (id, session_id, role, content, tool_calls, sequence_no, writer_principal, "
            "tool_call_id, parent_assistant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "t1",
                "S1",
                "tool",
                content,
                json.dumps([envelope]),
                1,
                "compose_loop",
                "call_set_pipeline",
                "a1-parent",
                "2026-05-06 00:00:00",
            ),
        )

    sequence = decode_tool_sequence(str(db_path), "S1")
    summary = sequence[0]["result_summary"]
    assert summary == content[:300] + "…"


def test_decode_tool_sequence_orders_same_timestamp_rows_by_sequence_no(tmp_path: Path) -> None:
    """Rev-4 (B2): canonical ordering key is ``sequence_no``. Insert rows whose
    ``created_at`` values are identical but whose ``sequence_no`` values are
    intentionally non-chronological; the decoder must follow ``sequence_no``,
    not ``created_at`` or insertion order."""
    path = tmp_path / "sessions.db"
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    same_ts = "2026-05-06 00:00:00"
    rows = [
        # Insert in sequence_no order [3, 1, 2] to prove that neither row.id
        # nor insertion accident drives the result.
        ("b", "S1", "audit", "", None, '[{"_kind":"composer_diagnostic_evidence"}]', 3, "compose_loop", None, None, same_ts),
        ("c", "S1", "user", "first", None, None, 1, "route_user_message", None, None, same_ts),
        ("a", "S1", "tool", "{}", None, '[{"_kind":"composer_visible_tool_event"}]', 2, "compose_loop", "call", "parent", same_ts),
    ]
    conn.executemany(
        "INSERT INTO chat_messages (id, session_id, role, content, raw_content, tool_calls, sequence_no, writer_principal, tool_call_id, parent_assistant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()

    sequence = decode_tool_sequence(str(path), "S1")
    assert sequence == [
        {"ts": same_ts, "role": role, "tool_name": None, "arguments_canonical": None, "result_summary": None}
        for role in ("user", "tool", "audit")
    ]


def test_read_only_uri_prevents_mutation(db_path: Path) -> None:
    """Sanity check: the helper must not be able to mutate the DB."""
    decode_tool_sequence(str(db_path), "S1")
    # Re-open separately and verify the rows are still exactly as inserted.
    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id = 'S1'").fetchone()[0]
    conn.close()
    assert count == 4  # the four S1 rows from the fixture
