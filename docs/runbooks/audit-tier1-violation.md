# Audit Tier-1 Violation Runbook

Use this runbook when any compose-loop audit counter that protects the chat
transcript or audit-grade transcript access becomes non-zero.

## Signals

| Counter | Severity | Meaning |
|---------|----------|---------|
| `composer.audit.tool_row_tier1_violation_total` | Critical | A compose-loop tool call succeeded, but the audit write failed. The system did work it cannot prove in the transcript. |
| `composer.audit.tool_row_integrity_violation_total` | Critical | A schema or writer invariant rejected an audit row, such as a duplicate tool-call id, invalid writer principal, or sequence collision. |
| `composer.audit.audit_access_log_write_failed_total` | High | A request for audit-grade transcript rows could not be recorded in `audit_access_log`; the API must fail closed and return no transcript rows. |
| `composer.audit.tool_row_persist_failed_during_unwind_total` | High | A plugin crashed and the best-effort failure-unwind audit write also failed. The plugin error remains primary, but audit evidence is incomplete. |
| `composer.audit.audit_grade_view_total` | Informational | Count of recorded audit-grade view requests, before the transcript is fetched, e.g. `GET /api/sessions/{id}/messages?include_tool_rows=true`. **Not yet met in 0.8.22:** The counter should count successful reads. |
| `composer.tool_call_cap_exceeded_total` | Informational | The composer emitted more tool calls in one turn than the configured cap and the turn was rejected before tool execution. |

The SLO for the two critical counters is zero. Treat any non-zero increment as
an incident until the affected session and database state are understood.

## Immediate Response

1. Stop retry loops for the affected session. Do not re-run compose turns to
   "fill in" missing rows; duplicate tool-call ids can create additional
   integrity failures.
2. Capture the deployment version, request id, session id, and counter name from
   the alert or logs. Do not copy tool payloads or row-level transcript content
   into the incident channel.
3. Check the API response contract:
   - `AuditIntegrityError` returns HTTP 500 with `error_type:
     audit_integrity_error` and no `messages` or `tool_rows` body fields.
   - `StaleComposeStateError` returns HTTP 409 with `error_type:
     stale_compose_state`.
   - `AuditAccessLogWriteError` returns HTTP 500 with `error_type:
     audit_access_log_write_failed` and no `messages` body field.
4. If `audit_access_log_write_failed_total` moved, verify that the transcript
   endpoint failed closed. Tool rows must not be returned unless the
   audit-grade view write succeeded.
5. Preserve the session database before manual repair attempts. Set `EVIDENCE_DIR`
   to an approved, persistent, private directory. The backup includes all chats.

```bash
(
  set -eu
  umask 077
  source_db="$PWD/data/sessions.db"
  evidence=$(mktemp -d "${EVIDENCE_DIR:?}/sessions.XXXXXXXX")
  cd "$evidence"
  sqlite3 -readonly "$source_db" ".backup sessions.db"
  sha256sum sessions.db > sessions.db.sha256
  printf 'Backup directory: %s\n' "$PWD"
)
```

Adjust the database path for the deployment. For staging, inspect
`deploy/elspeth-web.env` without printing secret values.

## Correlating a Reported Error to Its Server Log

A user can only quote what the browser showed them. Two fields make that
quotable value sufficient to find the server-side record:

- The `X-Request-ID` response header stamped by `RequestIdMiddleware`.
  **Not yet met in 0.8.22:** Every response should carry this header, but an HTTP 413 response issued before the middleware has no request ID.
- The `request_id` field in the error body. When set it is always equal to the
  header. A `null` value means no middleware stamped an id for that request —
  it does not happen in a normally-configured deployment, and it is the signal
  to check that `RequestIdMiddleware` is installed rather than to hunt for a
  correlation that was never minted. The same applies to `request_id` in the
  server log events below.

`request_id` sits in one of two positions, and which one depends on how the
error was rendered:

- **Under `detail`** (`{"detail": {"error_type": ..., "request_id": ...}}`) for
  anything raised as an `HTTPException` with a dict detail — Composer
  convergence 422s, execution and
  interpretation envelopes. A single app-level handler injects it there.
- **Top level** (`{"error_type": ..., "request_id": ...}`) for the named-
  exception handlers that render their `JSONResponse` directly:
  `audit_integrity_error`, `corrupt_preferences`, `audit_story_integrity_error`,
  `audit_story_not_recorded`, `stale_compose_state`,
  `audit_access_log_write_failed`, `run_already_active`,
  `fingerprint_key_missing`, `secret_decryption_failed`, `database_unavailable`
  and `storage_unavailable`.
- **Top level beside a list-shaped `detail`** for request-body validation
  failures (HTTP 422). The validation handler strips untrusted input before
  rendering the error list and adds the middleware-issued id separately.

For `HTTPException`s with a plain string `detail`, use the `X-Request-ID`
header because the body has no `request_id`.

Search the structured server log for that id. The terminal-error events are:

| Event | Emitted by | Meaning |
|-------|-----------|---------|
| `http_error_envelope` | app-level structured `HTTPException` handler | A dict-shaped HTTP error was returned. The event contains only the bounded middleware-issued `request_id` and status code; envelope fields are deliberately withheld. |
| `http_validation_error_envelope` | app-level request-validation handler | A redacted request-body validation 422 was returned. The event contains only the bounded middleware-issued `request_id` and status code; validation details and input are deliberately withheld. |
| `http_audit_integrity_error` | app-level `AuditIntegrityError` handler | An audit integrity check failed. `message` carries the raise-site text and `failed_turn_present` indicates whether the error has failed-turn metadata. |
| `run_recovery_record_damaged` | run recovery, at start-up and in its periodic pass | The stored record of the run named by `run_id` failed its integrity checks; only that run waits, and the server keeps serving. Another server on the same databases learns of the damage at its own next recovery pass. The record is the run's rows in the audit database and in the session database, where its start permit and its session's operation fence belong to it too. For an interrupted run, the recorded release (`runs.runtime_val_manifest_json`) and the latest checkpoint are checked as well. Repair the record: the next recovery pass then recovers the run without a restart. If it cannot be repaired and the damage is in the recorded release or in the latest checkpoint, end the run with `elspeth abandon <run_id> --settings <settings> --execute`: the run ends as `interrupted`, the next recovery pass closes it in the web application, and its session can start a new run. `elspeth abandon` refuses a run whose own row (`runs`) is damaged; repair that row first. |
| `run_recovery_candidate_failed` | run recovery, at start-up and in its periodic pass | Recovery of the run named by `run_id` failed with `error_type`, at the place in the program that `traceback_frames` ends with. The run is left as it is, the other runs are recovered and the server keeps serving. Each pass tries the run again; the failure is logged once for as long as it lasts, and `run_recovery_candidate_no_longer_fails` follows when it is over. A failure that stays needs a repair of the cause, such as a store that is away. |
| `run_recovery_rows_without_an_id` | run recovery, at start-up and in its periodic pass | The session database holds `rows` run rows whose own run or session id is malformed. They belong to no run that could be named, so none of them is recovered, and every other run is. Logged when the number changes. Repair the ids. |
| `recovery_task_cancelled` | the web server's recovery task | The task that recovers runs ended although nobody asked it to. Without it no run is recovered any more, so the server stops: it refuses new work and ends. Start it again; its start recovers the runs. If the line comes back, keep the log from before it and report it. |
| `session_archive_leftover_kept` | the clean-up of deleted sessions' files, at start-up and in each periodic pass | The files or the deletion record of the deleted session named by `session_id` could not be read or cleared (`error_type`). They stay where they are; every other session is cleaned up and the server keeps serving. Logged once per cause; `leftovers_kept` is how many there are now. Repair the file store, or examine `.archive_quarantine/v1/<session_id>` in the data folder. Each pass tries again, and `session_archive_leftover_settled` follows when it is over. |
| `session_upload_leftover_kept` | the server's start | The files that an interrupted upload left in the session named by `session_id` do not fit their stored record, or could not be read (`error_type`). They are left as they are, reading such a file is refused, and every other session is served. Restore the file or the record; the next start tries again. `session_id` is empty for a folder that is named after no session. |
| `session_archive_folder_unknown_entries` | the same clean-up | The folder of the deletion records holds `entries` entries whose name is not a session id in its usual form (lower case, with hyphens), or that stand beside the version folder `v1`. They are never read or deleted. Logged when the number changes. |
| `periodic_orphan_cleanup_escalating` | the periodic pass | Five or more passes in a row got no answer from the session database or the file store (`consecutive_failures`). The server keeps running and each pass tries again; `periodic_orphan_cleanup_resumed` or `periodic_archive_cleanup_resumed` follows when it is over. Restore the store that is away. |

These event names are stable identifiers. Do not rename them without updating
dashboards and this runbook.

## Triage Queries

Run these against the session database copy or under a maintenance window.

```sql
-- Tool rows without a same-session assistant parent.
SELECT tool.id, tool.session_id, tool.tool_call_id, tool.parent_assistant_id
  FROM chat_messages tool
  LEFT JOIN chat_messages assistant
    ON assistant.id = tool.parent_assistant_id
   AND assistant.session_id = tool.session_id
   AND assistant.role = 'assistant'
 WHERE tool.role = 'tool'
   AND assistant.id IS NULL;

-- Tool-call state rows without a matching tool transcript row.
SELECT cs.id, cs.session_id, cs.version
  FROM composition_states cs
  LEFT JOIN chat_messages cm
    ON cm.composition_state_id = cs.id
   AND cm.role = 'tool'
 WHERE cs.provenance = 'tool_call'
   AND cs.version > 0
   AND cm.id IS NULL
   AND NOT EXISTS (
       SELECT 1 FROM composition_proposals p
        WHERE p.session_id = cs.session_id AND p.committed_state_id = cs.id
   );

-- Duplicate tool-call ids in one session.
SELECT session_id, tool_call_id, COUNT(*) AS count
  FROM chat_messages
 WHERE role = 'tool'
 GROUP BY session_id, tool_call_id
HAVING COUNT(*) > 1;

-- Audit-grade transcript requests that were recorded.
SELECT session_id, requesting_principal, request_path, timestamp
  FROM audit_access_log
 WHERE writer_principal = 'audit_grade_view'
 ORDER BY timestamp DESC
 LIMIT 20;
```

## Expected Recovery Shape

- For `tool_row_tier1_violation_total`, keep the compose result failed. Do not
  synthesize assistant/tool rows after the fact. Preserve the database and open a
  bug with the chained DB exception class and the failing helper path.
- For `tool_row_integrity_violation_total`, identify the invariant that rejected
  the row. Common causes are duplicate `tool_call_id`, stale compose state, or a
  writer outside `compose_loop` using the compose-turn primitive.
- For `audit_access_log_write_failed_total`, repair the `audit_access_log` write
  path first. The transcript endpoint may be retried only after the logging write
  succeeds.
- For `tool_row_persist_failed_during_unwind_total`, investigate both the
  original plugin crash and the audit-write failure. The plugin crash is the
  primary user-facing failure, but the audit failure is still operationally
  urgent.

## Production-Deploy Follow-Ups

Before production deployment, verify the alert route for compose-loop Tier-1
audit failures and dashboard visibility for the compose-loop audit counters.
