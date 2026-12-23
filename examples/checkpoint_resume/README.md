# Checkpoint/Resume Example

Demonstrates crash recovery and graceful shutdown. Finished rows are recorded with the output write itself, so an interrupted run resumes without repeating them. Checkpoints keep the trigger times of open batches.

## What This Shows

A 20-row pipeline with checkpointing every 5 rows. If interrupted (Ctrl-C or crash), the run can be resumed from the last checkpoint.

```
source (20 rows) ─(validated)─> passthrough ─(processed)─> [status_gate] ─┬─ active.csv
                                                                           └─ other.csv
```

## Running

```bash
# Run the full pipeline
elspeth run --settings examples/checkpoint_resume/settings.yaml --execute
```

## Demonstrating Resume

### Step 1: Start a run and interrupt it

```bash
# Start the pipeline
elspeth run --settings examples/checkpoint_resume/settings.yaml --execute

# Press Ctrl-C while it's running to trigger graceful shutdown
# The pipeline will: flush buffers, write checkpoint, mark run INTERRUPTED
# Second Ctrl-C force-kills immediately (no checkpoint)
```

### Step 2: Check what happened

```bash
# The run is now INTERRUPTED with a checkpoint saved
# Look at the output files — only partially written
```

### Step 3: Resume from checkpoint

```bash
# Dry-run first — see what would happen
elspeth resume <run_id> \
  --settings examples/checkpoint_resume/settings.yaml \
  --database examples/checkpoint_resume/runs/audit.db

# Execute the resume — processes only unfinished rows
elspeth resume <run_id> \
  --settings examples/checkpoint_resume/settings.yaml \
  --database examples/checkpoint_resume/runs/audit.db \
  --execute
```

The resume skips rows that were already persisted. Each output file ends up as an uninterrupted run would have left it.

If the source lifecycle is still `interrupted` and there are no persisted rows left
to replay, ELSPETH refuses to mark the run complete:

```json
{
  "event": "not_resumable",
  "reason": "source_not_exhausted"
}
```

That refusal is intentional. Current resume replays persisted row payloads through
the audit trail; it does not reopen the original source and prove that unread input
rows do not exist. Start a fresh run for that case, or use a future source-aware
resume path once implemented.

## Checkpoint Configuration

```yaml
checkpoint:
  enabled: true
  frequency: every_n          # At most one checkpoint per output write
  checkpoint_interval: 5      # N = 5 rows
```

### Frequency Options

| Frequency | Trade-off |
|-----------|-----------|
| `every_row` | One checkpoint for each output write. |
| `every_n` | One checkpoint for each output write in which a multiple of N finished rows is reached. |
| `aggregation_only` | The same as `every_row`: the two values act alike today. |

Finished rows are recorded with the output write, not in the checkpoint, so
the frequency does not decide how many rows a resume repeats. Whatever the
frequency, a mid-source interrupt may be refused if unread source rows could
exist.

## Graceful Shutdown

When you press Ctrl-C during a run:

1. Signal handler sets a shutdown flag
2. Processing loop finishes the current row
3. Aggregation buffers are flushed
4. Pending sink writes complete
5. Checkpoint is created at current position
6. Run is marked `INTERRUPTED` (resumable)
7. CLI exits with code 3

A second Ctrl-C force-kills immediately (no checkpoint, run marked `FAILED`).

## Key Concepts

- **Checkpoints are stored in the Landscape database** — no separate checkpoint files
- **Topology validation on resume**: ELSPETH verifies the pipeline config hasn't changed
- **Sinks keep their configured mode** on resume — the run's earlier rows come back from the audit trail, so there is no duplicate output and no leftover content from an earlier run
- **Idempotent**: Resume is safe to run multiple times
