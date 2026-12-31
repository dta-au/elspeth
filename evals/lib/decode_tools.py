"""Decode `chat_messages.tool_calls` audit envelopes for a composer session.

Diagnostic helper used by composer reliability investigations. Reads the
sessions DB read-only (SQLite `mode=ro` URI) and crashes loud when the DB or
session is missing — silent defaults would be evidence tampering on a Tier 1
audit-derived dataset.

Usage (CLI)::

    python -m evals.lib.decode_tools data/sessions.db <session_id>

Usage (library)::

    from evals.lib.decode_tools import decode_tool_sequence
    seq = decode_tool_sequence("data/sessions.db", session_id)
    for entry in seq:
        print(entry["ts"], entry["role"], entry["tool_name"])

Each returned dict has keys ``ts``, ``role``, ``tool_name``,
``arguments_canonical`` (parsed JSON object or ``None``), and
``result_summary`` (string truncated to 300 chars or ``None``). Rows whose
``tool_calls`` envelope is not an `_kind == "audit"` invocation envelope (e.g.,
`llm_call_audit` LLM-call records or rows with no envelope) are returned with
``tool_name=None``, ``arguments_canonical=None``, ``result_summary=None`` so
callers see the full chronology, not just the audit subset. Malformed and
earlier-release invocation evidence stops decoding before any CLI output.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation

_RESULT_SUMMARY_MAX = 300

DecodedRow = dict[str, object]


def decode_tool_sequence(db_path: str, session_id: str) -> list[DecodedRow]:
    """Return the ordered chat-message sequence for ``session_id``.

    Crashes loud (FileNotFoundError / ValueError) on missing DB or session.
    The SQLite connection is opened with ``mode=ro`` so the helper can never
    mutate the audit DB even by accident.
    """
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"sessions DB not found: {db_path}")

    uri = f"file:{quote(str(path))}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT created_at, role, tool_calls
            FROM chat_messages
            WHERE session_id = ?
            ORDER BY sequence_no
            """,
            (session_id,),
        ).fetchall()

    if not rows:
        raise ValueError(f"no chat_messages rows for session {session_id!r}")

    decoded: list[DecodedRow] = []
    for row in rows:
        invocation = _extract_audit_invocation(row["tool_calls"])
        decoded.append(
            {
                "ts": row["created_at"],
                "role": row["role"],
                "tool_name": invocation.tool_name if invocation is not None else None,
                "arguments_canonical": _arguments(invocation.arguments_canonical) if invocation is not None else None,
                "result_summary": _truncate(invocation.result_canonical, _RESULT_SUMMARY_MAX) if invocation is not None else None,
            }
        )
    return decoded


def _extract_audit_invocation(tool_calls_json: str | None) -> StoredToolInvocation | None:
    """Read one public invocation, optionally followed by the planner's visible companion."""
    if tool_calls_json is None:
        return None

    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.contracts.json_parser import parse_json_strict

    if type(tool_calls_json) is not str:
        raise AuditIntegrityError("Stored tool_calls must be JSON text")
    parsed, error = parse_json_strict(tool_calls_json)
    if error is not None:
        raise AuditIntegrityError("Stored tool_calls JSON is malformed")
    if parsed is None:
        return None
    if type(parsed) is not list or any(type(item) is not dict for item in parsed):
        raise AuditIntegrityError("Stored tool_calls must be an array of objects")

    from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation, is_stored_tool_invocation_envelope

    invocations = [item for item in parsed if is_stored_tool_invocation_envelope(item)]
    if not invocations:
        return None
    if len(invocations) > 1:
        raise AuditIntegrityError("Stored tool_calls contain multiple invocations")
    if len(parsed) > 1:
        from elspeth.web.composer.visible_tool_event import VISIBLE_TOOL_EVENT_KIND

        if len(parsed) != 2 or parsed[1].get("_kind") != VISIBLE_TOOL_EVENT_KIND:
            raise AuditIntegrityError("Stored tool_calls have an invalid invocation companion")
    return StoredToolInvocation.from_envelope(invocations[0])


def _arguments(raw: str) -> dict[str, object]:
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.contracts.json_parser import parse_json_strict

    parsed, error = parse_json_strict(raw)
    if error is not None or type(parsed) is not dict:
        raise AuditIntegrityError("Stored tool arguments must be a JSON object")
    return parsed


def _truncate(raw: str | None, limit: int) -> str | None:
    if raw is None:
        return None
    if len(raw) <= limit:
        return raw
    return raw[:limit] + "…"


def _main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: python -m evals.lib.decode_tools <db_path> <session_id>\n")
        return 64  # EX_USAGE
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.web.composer.stored_tool_invocation import EarlierReleaseStoredToolInvocationError

    db_path, session_id = argv
    try:
        sequence = decode_tool_sequence(db_path, session_id)
    except EarlierReleaseStoredToolInvocationError:
        sys.stderr.write("Cannot decode tool evidence from an earlier release.\n")
        return 65
    except AuditIntegrityError:
        sys.stderr.write("Cannot decode malformed tool evidence.\n")
        return 65
    json.dump(sequence, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover — exercised via CLI smoke test
    raise SystemExit(_main(sys.argv[1:]))
