# Runbook: Investigate Routing

Explain why a row, token, or pipeline branch reached a specific destination.

Current as of 2026-05-20. This runbook uses the ADR-019 two-axis terminal
model: `token_outcomes.completed`, `token_outcomes.outcome`, and
`token_outcomes.path`.

---

## When To Use

- An auditor asks why a row was flagged, discarded, routed, or written.
- A row appears in an unexpected sink.
- A composed or hand-authored pipeline needs routing proof before rerun.
- You need to distinguish success, failure, and transient terminal paths.

## Inputs

[Confirm the audit database](database-maintenance.md#assess-current-state) before using the example path `runs/audit.db`. The CLI default is `data/audit.db`.

- Landscape database path, usually from `settings.yaml` or the run environment.
- Run ID.
- Row ID or token ID.
- The settings file used for the run, when available.

## Preferred Procedure

### Step 1: Identify The Run

```bash
sqlite3 -readonly runs/audit.db "
  SELECT run_id, status, started_at, completed_at, config_hash
  FROM runs
  ORDER BY started_at DESC
  LIMIT 10;
"
```

If you are working from the Web UI, use `landscape_run_id` for these queries and
the Web run ID for the diagnostics endpoint.

### Step 2: Find The Row Or Token

Find recent rows for a run:

```bash
sqlite3 -readonly runs/audit.db "
  SELECT row_id, row_index, source_data_hash
  FROM rows
  WHERE run_id = '<RUN_ID>'
  ORDER BY ingest_sequence DESC
  LIMIT 20;
"
```

Find tokens for a row:

```bash
sqlite3 -readonly runs/audit.db "
  SELECT t.token_id, t.row_id, f.depth, f.kind, f.member_key, t.created_at
  FROM tokens t
  LEFT JOIN token_lineage_frames f
    ON f.run_id = t.run_id
   AND f.token_id = t.token_id
  WHERE t.run_id = '<RUN_ID>'
    AND t.row_id = '<ROW_ID>'
  ORDER BY t.created_at, t.token_id, f.depth;
"
```

A token has one lineage frame per fork or expand it descends from (`depth` 0
is the outermost); for a `fork` frame, `member_key` is the branch name. A token
that never forked or expanded has no frame (NULL columns).

### Step 3: Use `elspeth explain`

Use the CLI lineage read path before writing ad hoc SQL.

```bash
elspeth explain --run <RUN_ID> --row <ROW_ID> --database runs/audit.db
```

For non-interactive output:

```bash
elspeth explain --run <RUN_ID> --row <ROW_ID> --database runs/audit.db --no-tui
elspeth explain --run <RUN_ID> --token <TOKEN_ID> --database runs/audit.db --json
```

The explain output is the preferred evidence because it uses the maintained
Landscape query repositories and formatter.

### Step 4: Inspect Terminal Outcomes

Use direct SQL only when you need raw records for an incident note or audit
packet.

```bash
sqlite3 -readonly -header -column runs/audit.db "
  SELECT
    t.row_id,
    t.token_id,
    o.completed,
    o.outcome,
    o.path,
    o.sink_name,
    o.batch_id,
    o.error_hash,
    o.recorded_at
  FROM tokens t
  LEFT JOIN token_outcomes o
    ON o.run_id = t.run_id
   AND o.token_id = t.token_id
  WHERE t.run_id = '<RUN_ID>'
    AND t.row_id = '<ROW_ID>'
  ORDER BY t.created_at, o.recorded_at;
"
```

Interpretation:

- `completed = 1` means the token has a terminal outcome.
- `outcome = success` means the producer reported successful terminal handling.
- `outcome = failure` means the producer reported failed terminal handling.
- For gates, `gate_discarded` means a successful route to `discard`.
  `gate_error_discarded` means the gate could not choose a route and
  `on_error: discard` dropped the row. Check the failed gate state for the
  reason. A named error sink gives `on_error_routed` instead.
- `outcome = transient` marks a completed path such as `fork_parent`,
  `expand_parent` or `batch_consumed`. A `buffered` token has `completed = 0`
  and a NULL `outcome`.
- `path` explains the producer-declared terminal path.

### Step 5: Inspect Routing Events

```bash
sqlite3 -readonly -header -column runs/audit.db "
  SELECT
    ns.step_index,
    ns.node_id,
    n.plugin_name,
    e.label AS edge_label,
    re.mode,
    re.ordinal,
    re.reason_hash
  FROM routing_events re
  JOIN node_states ns
    ON ns.state_id = re.state_id
  JOIN nodes n
    ON n.run_id = ns.run_id
   AND n.node_id = ns.node_id
  JOIN edges e
    ON e.run_id = ns.run_id
   AND e.edge_id = re.edge_id
  JOIN tokens t
    ON t.run_id = ns.run_id
   AND t.token_id = ns.token_id
  WHERE ns.run_id = '<RUN_ID>'
    AND t.row_id = '<ROW_ID>'
  ORDER BY ns.step_index, re.ordinal, re.event_id;
"
```

Do not evaluate stored or configured expressions with Python `eval`. If a
condition needs source-level inspection, review the pipeline settings and the
production expression parser path instead.

### Step 6: Inspect Validation Or Transform Errors

Source validation errors:

```bash
sqlite3 -readonly -header -column runs/audit.db "
  SELECT node_id, row_id, destination, schema_mode, error, created_at
  FROM validation_errors
  WHERE run_id = '<RUN_ID>'
    AND (row_id = '<ROW_ID>' OR '<ROW_ID>' = '');
"
```

Transform errors for the row:

```bash
sqlite3 -readonly -header -column runs/audit.db "
  SELECT te.transform_id, te.token_id, te.destination, te.error_details_json, te.created_at
  FROM transform_errors te
  JOIN tokens t
    ON t.run_id = te.run_id
   AND t.token_id = te.token_id
  WHERE te.run_id = '<RUN_ID>'
    AND t.row_id = '<ROW_ID>';
"
```

`error_details_json` is the recorded reason. A `transform_errors` row is
attempt evidence; the token's terminal outcome, and the `error_hash` that goes
with it, are in `token_outcomes` (Step 4).

### Step 7: Source-Validation Discards (No Token Exists)

A row discarded at source validation (`on_validation_failure: discard`) is
never admitted into the pipeline: it has no `rows` entry, no token, and no
terminal outcome, and the `source_load` operation completes normally. Token-
and outcome-anchored queries return nothing for it. The recorded reason lives
in `validation_errors` with `destination = 'discard'`. These entries have no
row ID. Replace both `<ROW_ID>` placeholders in the first Step 6 query with
empty text, leaving the quotes. The reason also appears on these web surfaces:

- `GET /api/runs/<id>/diagnostics` — the `discards` section carries the
  recorded, boundary-scrubbed rejection reasons (`summary.discard_count` is
  the unbounded total).
- Run accounting — `accounting.source.rows_read` (rows the source read),
  `rows_processed` (rows admitted), and `rows_rejected` (rows discarded at
  source validation; always equals `discard_summary.validation_errors`).
- The web service log — the `run_completed_with_discarded_rows` warning on
  completion includes both run IDs, stages, node IDs and counts.

`ELSPETH_PLANNER_REJECTION_DETAIL_LOG` does not apply here: it is a
compose-time seam that logs why the Composer planner rejected a *candidate
pipeline* during authoring. It never logs runtime source-row validation
failures; use the `discards` diagnostics section above instead.

## Common Findings

| Symptom | Check |
|---------|-------|
| All rows took the same branch | Compare routing events across several rows and inspect the configured condition. |
| Row was discarded | Check validation and transform errors, then inspect `token_outcomes.path`. |
| Run is `empty` and rows "vanished" | Step 7: source-validation discards leave no token; read `diagnostics.discards` / `validation_errors`. |
| Row entered a batch | Check `token_outcomes.batch_id` and batch records for the same run. |
| `explain` cannot find a row | Confirm the row belongs to the supplied run ID; row/run ownership is enforced. |
| Terminal count looks wrong | Use `completed`, not the retired `is_terminal` column. |

## See Also

- [Configuration Reference](../reference/configuration.md)
- [Incident Response](incident-response.md)
- [Database Maintenance](database-maintenance.md)
- [Architecture Overview](../../ARCHITECTURE.md)
