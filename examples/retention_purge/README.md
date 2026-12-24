# Payload retention and managed cleanup

Run a five-row document classification pipeline, check that an unmanaged
preview is refused and inspect a retained row. This standalone example
leaves the payloads in place. Run these commands from the repository root.

## Running

### Step 1: Run the pipeline

```bash
elspeth run --settings examples/retention_purge/settings.yaml --execute
```

The classification gate routes each document to `public_docs.csv` or
`restricted_docs.csv` under `examples/retention_purge/output/`. The expected
run status is `completed` with exit code 0.

### Step 2: Inspect the payloads

```bash
# Payloads are stored in the configured directory
ls examples/retention_purge/runs/payloads/
```

### Step 3: Check the refusal outside managed mode

Run this command separately. **Exit code 1 is expected.**

```bash
elspeth purge --settings examples/retention_purge/settings.yaml --dry-run
```

The command reports `Use elspeth --managed purge on the enrolled host.`
The example has no managed deployment. The refusal leaves the completed
run and its payloads unchanged. Continue to step 4.

For an enrolled single-host Linux deployment, follow the
[managed cleanup instructions](../../docs/runbooks/database-maintenance.md#preview-and-confirm).
Use verified local storage and stop managed clients cleanly before a
SQLite preview. If preview reports a busy deployment, wait for shutdown
and retry. Preserve all database files and sidecars.

### Step 4: Verify the audit trail

```bash
# interactive TUI (a row/token selector is optional in interactive mode)
elspeth explain \
  --run latest \
  --settings examples/retention_purge/settings.yaml \
  --database examples/retention_purge/runs/audit.db

# Non-interactive text output requires a row or token selector
DB=examples/retention_purge/runs/audit.db
ROW_ID="$(sqlite3 "$DB" \
  'SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) ORDER BY ingest_sequence LIMIT 1')"
elspeth explain \
  --run latest \
  --row "$ROW_ID" \
  --no-tui \
  --settings examples/retention_purge/settings.yaml \
  --database "$DB"
```

Supplying the settings file gives `explain` the configured payload-store
location, so it can resolve retained payload content instead of reporting it
as unavailable.

## Payload Store Configuration

```yaml
payload_store:
  backend: filesystem
  base_path: examples/retention_purge/runs/payloads
  retention_days: 7
```

An explicit managed purge uses this positive whole number of days to
select runs finished more than seven days ago. The setting schedules
no automatic deletion. A preview makes no changes. Confirmed cleanup
can require several explicit invocations.

## Payload Store vs Audit Trail

Landscape keeps the audit records even when managed cleanup retires a
run's payloads.

| Payload store (blob content) | Audit trail |
|------------------------------|-------------|
| Row source data | Row metadata + hashes |
| Operation input/output bodies | Operation records + content hashes |
| External call request/response | Call records + timing + hashes |
| Routing reason payloads | Routing events + decision metadata |

You can compare retained bytes with the recorded hash. A hash alone cannot
reconstruct deleted content. Runs can share identical payload bytes, so
retiring a reference need not remove a file. Retiring a run's payloads
can prevent replay even when another run still needs those bytes.
