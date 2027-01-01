# Checkpoint/Resume Example

Demonstrates crash recovery and graceful shutdown. Finished rows are recorded with the output write itself, so an interrupted run resumes without repeating them. Checkpoints keep the trigger times of open batches.

## What This Shows

A 20-row pipeline that writes a checkpoint every 5 finished rows. If it is interrupted (Ctrl-C or crash), a resume processes only the rows that are not finished. The checkpoint does not decide which rows those are.

The source sets `snapshot_for_resume: true`. The run then seals the source's rows before it processes the first one, so a
run that is stopped in the middle of the file can be resumed. Without that option such a run cannot be resumed; see
[below](#a-source-without-a-snapshot).

```
source (20 rows) ─(validated)─> passthrough ─(processed)─> [status_gate] ─┬─ active_customers.csv
                                                                           └─ other_customers.csv
```

## Running

```bash
# Run the full pipeline
elspeth run --settings examples/checkpoint_resume/settings.yaml --execute
```

## Demonstrating Resume

### Step 1: Start a run and interrupt it

```bash
umask 077
elspeth run --settings examples/checkpoint_resume/settings.yaml --execute

# Press Ctrl-C once as soon as [PROCESS] Processing appears. These 20 rows finish quickly.
# An earlier interrupt can stop startup before there is a run to resume.
# The pipeline will: write the finished rows, write a checkpoint, mark the run INTERRUPTED
# A second Ctrl-C can end a lock wait or interrupt shutdown
```

### Step 2: Check what happened

```bash
# The run is now INTERRUPTED with a checkpoint saved
# Look at the output files — only partially written
```

### Step 3: Resume the run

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

### A source without a snapshot

`snapshot_for_resume` defaults to `false`. A run that is stopped in the middle of such a source cannot be resumed. Its
report says so in place of the resume command:

```
Rows in work when the run stopped: 1
This run cannot be resumed: source lifecycle is incomplete (primary=interrupted) — resume replays only persisted row payloads, so unread source rows may exist; start a fresh run
```

and `elspeth resume <run_id> --settings examples/checkpoint_resume/settings.yaml --format json` refuses the run:

```json
{
  "event": "not_resumable",
  "reason": "source_not_exhausted"
}
```

That refusal is intentional. A resume replays the rows that the run had stored; it does not open the source again, and
it cannot prove that no unread rows exist. Start a fresh run for that case, or set `snapshot_for_resume: true` before
the run, as this example does. The option is for a pipeline with one finite CSV or JSON source and holds at most 64 MiB
of rows; the [resume runbook](../../docs/runbooks/resume-failed-run.md#opt-in-source-snapshots) has the details.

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

Ctrl-C pauses a run. It does not cancel it, and it fails no row. A
termination signal from the host (SIGTERM) does the same. When you press
Ctrl-C during a run:

1. Signal handler sets a shutdown flag
2. The step that is running finishes, and no further step starts
3. The row in work is kept undecided for the resume: it is not failed
4. Sink writes of finished rows complete
5. Checkpoint is created at current position
6. Run is marked `INTERRUPTED` (resumable)
7. CLI exits with code 3 and prints the `elspeth resume` command when the run can be resumed, or the reason why it cannot

Rows that an aggregation holds stay held: nothing is flushed early. The
resume runs the kept row through its steps again, so a step that had already
finished for that row is called once more.

A second Ctrl-C ends a supported lock wait if one is in progress. Otherwise it interrupts the process. A third Ctrl-C interrupts the process in either case.

## Key Concepts

- **Checkpoints are stored in the Landscape database** — no separate checkpoint files
- **Topology validation on resume**: ELSPETH verifies the pipeline config hasn't changed
- **Sinks keep their configured mode** on resume — the run's earlier rows come back from the audit trail, so there is no duplicate output and no leftover content from an earlier run
- **Idempotent**: Resume is safe to run multiple times
