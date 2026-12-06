# Retention/Purge Example

Demonstrates payload retention: store large blobs in a configured payload store during processing, then trace them through the audit trail. Payload purge is not available in this release. Payloads are retained.

## What This Shows

A document classification pipeline with an explicit `payload_store` configuration. After a run completes, the payloads stay in the store and the Landscape audit trail (hashes, metadata, lineage) records them.

```
source ─(validated)─> passthrough ─(processed)─> [classification_gate] ─┬─ public.csv
                                                                         └─ restricted.csv
```

## Running

### Step 1: Run the pipeline

```bash
elspeth run --settings examples/retention_purge/settings.yaml --execute
```

### Step 2: Inspect the payloads

```bash
# Payloads are stored in the configured directory
ls examples/retention_purge/runs/payloads/
```

### Step 3: Payload purge

Payload purge is not available in this release. `elspeth purge` prints an
error, exits non-zero and changes nothing, including with `--dry-run`. The
payloads from step 1 are retained.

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
  'SELECT row_id FROM rows ORDER BY row_index LIMIT 1')"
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
  backend: filesystem                           # Storage backend
  base_path: examples/retention_purge/runs/payloads  # Where blobs are stored
  retention_days: 7                             # Accepted; no effect in this release
```

In this release `retention_days` has no effect: payload purge is not available,
so payloads are retained. Plan payload storage accordingly.

## Payload Store vs Audit Trail

Payload purge is not available in this release, so no blob content is deleted.
The table shows the split between blob content in the payload store and the
audit-trail records that reference it.

| Payload store (blob content) | Audit trail |
|------------------------------|-------------|
| Row source data | Row metadata + hashes |
| Operation input/output bodies | Operation records + content hashes |
| External call request/response | Call records + timing + hashes |
| Routing reason payloads | Routing events + decision metadata |

The audit trail holds a hash of every payload, so integrity can be checked from
the audit trail alone.

## Purge CLI Options

Payload purge is not available in this release. `elspeth purge` prints an
error, exits non-zero and changes nothing, whatever options are given.

## Key Concepts

- **Content-addressable storage**: Payloads stored by content hash (deduplication)
- **Retention policy**: Payload purge is not available in this release, so `retention_days` has no effect and payloads are retained
