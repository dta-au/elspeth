# Inspect retained payloads

Run a five-row document classification pipeline, check the cleanup refusal
and inspect a retained row. Run these commands from the repository root.
**Not yet met in 0.8.22:** Payload cleanup is planned and files still accumulate.
Do not delete them by hand. See [payload retention](../../docs/runbooks/database-maintenance.md#payload-retention).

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

### Step 3: Check the cleanup refusal

Run this command separately. **Exit code 2 is expected.**

```bash
elspeth purge --settings examples/retention_purge/settings.yaml --dry-run
```

Both `purge` and `reconcile-payloads` write the same message to standard
error, including in managed mode.

> Payload cleanup is unavailable in this build, so no files were removed.

The completed run and its files remain in place. Repeat step 2 to check.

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
```

## Payload Store vs Audit Trail

| Payload store (blob content) | Audit trail |
|------------------------------|-------------|
| Row source data | Row metadata + hashes |
| Operation input/output bodies | Operation records + content hashes |
| External call request/response | Call records + timing + hashes |
| Routing reason payloads | Routing events + decision metadata |

Keep the payload directory with its audit database. A hash can verify
retained bytes but cannot reconstruct missing content.
