# Runbook: Resume Failed Run

Resume a pipeline that crashed or was interrupted.

---

## Symptoms

- Pipeline process terminated unexpectedly
- Run status shows `running` but process is not active
- Error message: "Run is in progress under live leader"

---

## Prerequisites

[Confirm the audit database](database-maintenance.md#assess-current-state) before using the example path `runs/audit.db`. The CLI default is `data/audit.db`.

- Access to the original Landscape database with its `checkpoints` table
- Access to the configuration file used for the original run
- The original payload store, including any sealed source snapshot and row
  payloads. Retain it together with the audit database and checkpoints.

---

## Opt-in Source Snapshots

For a finite, single-source CSV or JSON pipeline, set
`snapshot_for_resume: true` in the source options **before the original run**.
For example, this source section routes accepted rows to an existing sink named
`output`:

```yaml
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      snapshot_for_resume: true
      schema:
        mode: observed
      on_validation_failure: discard
```

The flag defaults to `false`. It is supported by the `csv` and `json` source
plugins, including the JSON plugin's JSONL format, for normal live execution.
A pipeline with multiple sources refuses this option.

Snapshot mode reads up to the end of the file or the [first fault that stops
the source](../reference/configuration.md#when-a-source-is-not-read-to-its-end).
It seals the emitted rows and the reason for any stop in the payload store
before any row reaches a downstream transform or sink. The serialized snapshot
is limited to **64 MiB**. This is
a spool-size limit, not a RAM limit or an input-file-size limit. Parsing and
holding the snapshot can use more memory, and downstream processing starts
only after sealing completes. An oversized snapshot fails before downstream
row processing.

Once the snapshot and completed source lifecycle are recorded, resume can
process the remaining sealed emissions even if the original file has changed
or been deleted. It uses the original row contracts, source row indexes,
quarantine decisions and validation-error identities; it does not reopen the
file or rerun source validation. Source rows discarded during validation stay
discarded.

If an error in ELSPETH itself stops the run while it hands over a source row,
the run can't be resumed. Start it again from the beginning. Rows that were
still waiting are recorded as abandoned.

Keep the original source options and the rest of the compatible configuration
for the resume attempt. Check eligibility first, then execute:

```bash
elspeth resume <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db
elspeth resume <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db --execute
```

A crash before sealing and source-lifecycle completion still leaves the source
incomplete and resume refuses. Missing or corrupt snapshot references,
metadata or payload bytes also refuse recovery; the current input file is not
a fallback. The usual checkpoint, authority and sink-effect checks still
apply. Resuming authorises the cost of completing the run. An unfinished
web retrieval step sends its request again, including POST. Check the
target of any uncertain output write before deciding how to proceed.

---

## Procedure

### Step 1: Identify the Failed Run

Use the Landscape run ID (`landscape_run_id` for a Web run). The commands
below assume `settings.yaml`. Otherwise pass `--settings` to `resume` and
`abandon`. For enrolled deployments use `elspeth --managed` in the managed
launch environment and always pass `--settings` explicitly.

Find the run ID of the failed run:

```bash
# List recent runs and their status
sqlite3 -readonly runs/audit.db "
  SELECT run_id, status, started_at, completed_at,
         (SELECT COUNT(*) FROM rows WHERE rows.run_id = runs.run_id) as source_rows
  FROM runs
  ORDER BY started_at DESC
  LIMIT 10;
"
```

Look for `failed` or `interrupted` runs, or `running` runs with no live leader.
Only live-mode runs can resume. The CLI refuses runs with JSON array,
document, S3 or Azure Blob outputs. Check those outputs before starting
a new run.

### Step 2: Check Checkpoint State

Verify checkpoints exist for the run:

```bash
sqlite3 -readonly runs/audit.db "
  SELECT checkpoint_id, sequence_number, created_at
  FROM checkpoints
  WHERE run_id = '<RUN_ID>'
  ORDER BY sequence_number DESC
  LIMIT 5;
"
```

If no checkpoints exist, the run cannot be resumed - you must start fresh.

### Step 3: Check Resume Compatibility

```bash
elspeth resume <RUN_ID>
```

Without `--execute`, the resume command checks whether the run can be resumed,
reports the resume point, and validates checkpoint compatibility. To actually
continue processing:

```bash
elspeth resume <RUN_ID> --execute
```

The resume command:
1. Loads the settings needed to validate checkpoint compatibility
2. Validates the latest checkpoint
3. Continues processing from that point when `--execute` is present
4. Records all events with the same run ID

### Step 4: Verify Completion

After the run completes:

```bash
# Check run status
sqlite3 -readonly runs/audit.db "SELECT status, completed_at FROM runs WHERE run_id = '<RUN_ID>';"

# Verify row and terminal-token counts
sqlite3 -readonly runs/audit.db "
  SELECT
    (SELECT COUNT(*) FROM rows WHERE run_id = '<RUN_ID>') as source_rows,
    (SELECT COUNT(*) FROM token_outcomes WHERE run_id = '<RUN_ID>' AND completed = 1) as terminal_tokens;
"
```

In linear pipelines the terminal-token count usually matches source rows. In
fork, expand, batch, or coalesce pipelines, use `elspeth explain` for a sample
row and confirm every live token reached an expected terminal path.

---

## Docker Resume

When running in Docker, select an exact tag that you have confirmed exists in
the registry. Use the same immutable image identity that created the
checkpoint. Resume checks the recorded engine release:

```bash
: "${IMAGE_TAG:?export an exact published sha-* or v* image tag}"
docker buildx imagetools inspect \
  "ghcr.io/dta-au/elspeth:${IMAGE_TAG}" >/dev/null

docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/state:/app/state \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  resume <RUN_ID> --settings /app/config/pipeline.yaml --execute
```

**Important:** Mount the original Landscape database and registered payload folder
at the paths in `pipeline.yaml` (here both under `/app/state`).

---

## Troubleshooting

### Incompatible Checkpoints

Resume requires the current checkpoint format and matching engine release.
Preserve incompatible stores with their original application and start a fresh
run on new stores.

### "Run <RUN_ID> not found"

The run ID doesn't exist in the audit database:

```bash
# List all run IDs
sqlite3 -readonly runs/audit.db "SELECT run_id FROM runs;"
```

### "Run has no resume baseline"

No checkpoint exists for the run. Start a new run instead:

```bash
elspeth run --settings pipeline.yaml --execute
```

### "Pipeline configuration changed since checkpoint was created"

The resume command validates the checkpoint against the settings it loads for
the resume attempt. If you need different settings, start a new run instead of
resuming the old one.

The message names the steps and options that differ. It names
`ELSPETH_FINGERPRINT_KEY` if the run started with another key, and also if a
password is another one, because the audit trail cannot tell the two apart. The
refused resume writes nothing: put the old key or password back and resume
again. Before you change the key, let interrupted runs finish.

### A source was not read to its end

The closing line says `was not read to its end` and names the place. The rows
before it were processed. Such a run has ended, so a resume cannot read the
rest. Correct the file and start a new run. If an output write failed after
all sources finished or stopped, `elspeth resume` can finish writing the rows
already read. It still reports any source that stopped early.

### A CSV output refused to append

If the file ends inside a quoted cell, the CSV output leaves it unchanged.
Close the quoted cell in the file and resume the same run with unchanged settings.
If the file ends in the middle of a character, restore the complete file
and resume the same run with unchanged settings.
Use `elspeth resume <run_id> --settings <settings.yaml> --execute`.
If you resume at once, the command can wait up to about five minutes. Let it wait.
The output inspects the repaired file again. Completed writes stay complete. If a write
still reports `UNKNOWN`, [preserve the evidence and check the target](sink-effect-recovery.md#finish-the-work-after-unknown).

### A row raised an unexpected error

The run stopped with a traceback from a transform (a plugin bug or an ELSPETH
failure), not with a routed row error. The row's work item is left `failed`
with no outcome, and the run cannot be recorded as completed while it is.

When this happens on an `elspeth join` follower, only that follower stops. The
leader goes on with the other rows. At the end of its input it takes the row
back and processes it, as soon as the follower has left the run. If the row
fails there too, the run stops with that error, and the steps below apply. If
you stop the run before that, it ends interrupted, and a resume processes the
row.

In ordinary streaming mode (`snapshot_for_resume: false`), resume can process
the row again only if the run had finished reading its source before it
stopped. For example, the error came after an aggregation or
collector that holds rows until the end of the source. If the source was still being read, as in a
single-process run where a transform raised mid-stream, resume refuses with
`source lifecycle is incomplete (…) — resume replays only persisted row
payloads, so unread source rows may exist; start a fresh run`. That refusal
comes before any row is requeued. Fix the cause and start a fresh run.

With [snapshot mode](#opt-in-source-snapshots), the finite source is already
sealed and recorded complete before downstream rows start. A downstream
failure can therefore leave both failed scheduler work and unprocessed sealed
emissions for resume. Recovery still requires the retained snapshot, compatible
checkpoint and the other resume gates described above.

Otherwise:

1. Fix the cause.
2. Run `elspeth resume <RUN_ID> --execute`. Resume returns each such row to
   the queue, records a `resume_requeue_failed` scheduler event for it, and
   processes it again from the node where its work started, under a new
   attempt number. A row that already has an outcome, including one routed to
   `on_error`, is not processed again. The one exception is a row that had
   split into several rows, described below.

Notes:

- The row is processed at least once more: an external call the failed
  attempt made before it raised may be made again, as when a crashed worker's
  row is taken over.
- The error can come just after a row was split (a `fork` or a transform that
  returns several rows) and before the new rows were queued. The original row
  then already has a `fork_parent` or `expand_parent` outcome, and resume
  still returns it to the queue. Resume queues the rows that were recorded and
  creates no second set. A transform that returned several rows is not called
  again. For a fork, the gate and any transform that ran before it in the same
  claim can be called again, as after a process that died at that point.
- If the cause is not fixed, resume fails the same way, the run stays
  `failed` and nothing is recorded as completed. Resume again after the fix.
  You can resume again at once: rows that the failed resume had taken are
  free again when it ends. If it stopped while it wrote an output, the next
  resume first waits for that write's own lease, up to 5 minutes.
- `elspeth abandon` refuses a `failed` run as resumable. To give up on the
  run instead, start a fresh one.

### "source lifecycle is incomplete" on a run that is still `running`

The run's leader died (crash, SIGKILL, evicted replica) before every source
was recorded as `exhausted` or `cut_short`. The run is still `running` with
an expired seat.
Resume refuses because it cannot prove that all source emissions were
retained. This covers ordinary streaming runs interrupted before source
completion and snapshot runs interrupted before sealing/lifecycle completion.
No resume can recover such an incomplete source; finalize the run
honestly instead:

```bash
# Dry run: shows the dead seat, source states, and the undecided work
elspeth abandon <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db

# Take the dead seat and finalize the run as interrupted
elspeth abandon <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db --execute
```

Undecided tokens are recorded as `abandoned` (ADR-038), followers are
departed, and the seat is vacated. Reprocess the source with a fresh run. If
the dry run reports `Resumable: yes`, use `elspeth resume` instead. If it
reports `Resumable: not while it is running`, a web server started the run (see
the next section).

### "this run was started by the web service and is still running there"

The refusal has the reason `run_owned_by_admitting_service`. A web server
continues such a run by itself, also after a restart, so there is normally
nothing to do. To take the run over from the command line, stop Web recovery
and wait for the leader to leave or its seat to expire. Preview the change:

```bash
elspeth abandon <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db --format json
```

Continue only if `admissible` is true, `forecast_abandoned_tokens` is null
and `resume_reason` names Web ownership. End the run and check that its
status is `interrupted`. Preview the resume to check the pipeline and
output types. The CLI checks existing append targets during execution.

```bash
elspeth abandon <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db --execute
elspeth resume <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db
elspeth resume <RUN_ID> --settings pipeline.yaml --database ./runs/audit.db --execute
```

A web run that is already `failed` or `interrupted` needs no `abandon`.

**Not yet met in 0.8.22.** If the web server freezes or its host sleeps,
the session lease expires 30 seconds after its last renewal by default.
If a source is still loading, recovery can then end the run.

---

### "The storage has not shown this file yet"

On shared network storage (`payload_store.shared: true`), a file that one
server wrote can become visible to another server late. ELSPETH looks again
for up to a second. If the file still does not show, the step that reads it
fails for that row only. The row follows the step's `on_error`, and the error
names the file and the row field. The run continues with the other rows.

Wait a few minutes, then run the affected rows again. A resume or a replay of
the same run gives the step the same error, also if the file shows by then.

There is one exception. If an earlier step split one row into several, and the
file was late for only some of them, a replay refuses the file to all of them.
The run itself is right, but its replay ends with exit code 4 and reports a
difference from the source run. If you need a run that can be replayed, start
the pipeline again as a new run once the file shows. Do not edit the audit
record.

- A `blob_rows` source checks its files before its first row. If one is not
  visible, the run stops before any row. Start it again.
- If a row names a late file that no step reads, the output contains the row
  with its reference unchanged.
- A late file that holds the run's own records, or that is late when another
  worker or a resume takes over a recorded row, still stops the run. Resume the
  run after a few minutes.
- If the same file is late in every run, it is probably gone. Look for it on
  the storage server itself. If it is not there, store the same file again, for
  example with a new upload, and run the rows again. If it is there, check the
  mount.
- A file that is missing from local storage, or that holds other bytes, still
  stops the run.

---

### "Payload reference is absent from source-run audit evidence" in a replay

A run cannot be replayed or verified if a step such as `value_transform`,
`type_coerce` or `reference_join` sets the field that holds a file reference,
and a later step reads that file. The same holds for other steps that declare
the field as new output. The run itself and its output are right, but the
replay or verification ends with exit code 4. To copy a reference into another
field, use `field_mapper`. Then start the pipeline again as a new run. That run
can be replayed and verified.

---

### The database was slow or stuck

A payload ledger step that meets a lock wait, a time limit or a lost
connection before its commit is repeated in a new transaction. The usual
wait budget is 30 seconds. A manifest check gets 30 seconds per group
of up to 100 members. While a run is at work, the first eight attempts in a
row that it loses to a deadlock or with its connection do not count towards
the budget. Time spent waiting for a server that accepts no connection
always counts. The first wait of a step is logged once as a warning:

```text
The payload ledger is waiting for the Landscape database (<dialect> <host> <database>) in its <step> step: <reason>. It repeats the step within its limits.
```

If the budget runs out, the run fails with the last database error, and a
note on that error says how long and how often the ledger waited, on which
database, and in which step. The note also says what is known about the
step:

- `This step saved nothing.` The `start` or `settle` step did not commit.
- `This step only reads.` The ledger was checking a record.
- `It is not known whether the step that this read confirms was saved.` The
  commit was sent and the read that confirms it ran out of time. The run
  ends with `PayloadCommitUnknown`. A resume reads the ledger and decides.

Before retrying, check [sink effects](sink-effect-recovery.md). A transform's
external call may be repeated. This is the state of 0.8.22 and falls short of
the promise that a resume writes nothing twice.

1. Check the database for a long-held lock, a long transaction or heavy load
   (PostgreSQL: `pg_stat_activity` and `pg_locks`; SQLite: another process
   that holds the file's write lock, or storage that is slow to complete a
   commit).
2. When the database answers again, check `elspeth resume <RUN_ID>` and
   add `--execute` to resume an eligible run.

Where a metrics exporter is installed, the counters
`payload_ledger_phase_waits_total`, `payload_ledger_phase_retries_total` and
`payload_ledger_phase_budget_exhausted_total` show such waits by step and
reason before a run fails. Steps are `start`, `settle`, `check` and
`confirmation`.

The time that a step itself needs does not use the budget up: to write, read
and check its payload files, and to run and commit its transaction. On
PostgreSQL a statement that reaches its time limit (6 seconds) is repeated,
from the start of its step, with twice the limit, and a warning names the step
and the new limit. That limit applies to this one operation. A stop request is
noticed when the running statement ends. That is at most its current limit,
which exceeds a minute only when a single statement has already used up 48
seconds.

A lock that another writer holds does not use the budget up while the run is
at work. The step waits for as long as the lock is held, and so does every
other write of the run on SQLite, where the file has one write lock. The wait
is logged as a warning at its start and once a minute:

```text
The run is waiting for the SQLite write lock of the Landscape database, which another writer holds (0 s so far). It goes on when the lock is released. Stopping this process ends the wait.
```

If the holder does not finish, find it as in step 1. To end the wait, stop
the process: Ctrl-C, or a stop of the web server. The run then waits for up to
80 seconds more, so that its finished rows are written if the lock is released
by then. After that nothing of the waiting write has run, and each write that
ends the run asks once, for half a second or a little more. A second Ctrl-C
skips the rest of the 80 seconds, and the command usually ends within five
seconds. A third one ends the process within a few seconds. The run is recorded as
interrupted if the database can be written by then, or as complete if only its
last writes were missing. Otherwise its record keeps the status `running`. You
resume the run when the lock is released and the ended process no longer counts
as working on the run, at most 80 seconds after it ended. A resume before that
is refused with `Run is in progress under live leader`. An export of the audit
record comes after the run's end: one Ctrl-C ends it, and
`elspeth export-resume` finishes it.

The cancel action of the web service does not end the wait of a run that has
begun to read its rows. The run stays at "cancelling" until the lock is
released. Then it decides the row in work, writes its finished rows and ends
as cancelled. If every row was finished before, it ends as complete.

On PostgreSQL most writes of a run wait inside the server. A command line run
looks for such a wait every five seconds and logs the same warning, which then
names `a lock in the Landscape database`. A stop ends such a wait too, by the
same rules: ELSPETH finds the session of the run by its name in
`pg_stat_activity` and cancels the waiting statement. See
[Database URLs](../reference/configuration.md#database-urls) for the name.

The page of a run in the Web interface says that the run waits for the audit
database, and since when, once the wait has lasted for five seconds. The notice
goes away when the run goes on. With PostgreSQL every server process can tell
it, whichever of them works the run. If the page says nothing, that does not
prove that the run does not wait: behind a connection proxy that does not pass
the name on, or while the database does not answer, ELSPETH cannot know.

The start of a run, a resume and a join wait in the same way. If you stop
one of these, the command does not wait for the lock. It says how far the
start came and exits with code 3:

- `Stopped before the run started; nothing was written`: there is no such run.
  Start it again.
- `Stopped while the run was starting, before its first row`: the run is
  recorded as interrupted.
- `Stopped before the run was taken over; nothing was changed`: run the same
  `elspeth resume` again.
- `Stopped before this worker joined run <run>`: run the same `elspeth join`
  again.

> **Not yet met in 0.8.22.** A second worker can change which rows go into a
> group, their order, or which branches reach a merge first. `elspeth join`
> refuses runs with a count trigger (including a condition that reads
> `batch_count`), an aggregation or collector fed by a split, one aggregation
> feeding another, or a merge that can finish without all branches.
> It also refuses runs where a split, a fork or a step after a split,
> fork or group sends ordinary rows to a local CSV output with an
> observed or flexible schema, even in append mode.
> To use several workers, declare all the output fields in a fixed schema.
> See [which runs can take another
> worker](../guides/user-manual.md#adding-a-worker). Let the running worker finish
> alone. If it has stopped, use `elspeth resume <run_id> --settings <settings_file>` to check how to continue.

The web service records a run that was cancelled during its start at its next
recovery pass.

A row whose lock wait you stopped goes back to the queue, and a resume begins
it again at once. If the lock is still held at that moment, or if the row's
decision was being written, the resume can wait up to 5 minutes for that row.

On PostgreSQL the lock of a holder whose machine has
disappeared is released after about 60 seconds, because both ends probe a
silent connection (30 seconds idle, then 3 probes 10 seconds apart; the
`keepalives_*` values of the database URL win, but payload enrolment refuses
a URL that carries them), or after up to about 15 minutes if an answer of the
server was on its way to that machine.

Outside a run, and while the end of a stopped or failed run is written, a
write on SQLite asks for the lock again for up to the run liveness window (80
seconds) only. The first refusal is logged once as a warning:

```text
A Landscape write is waiting for the SQLite write lock. It asks again for up to 80 s.
```

With `--format json` the warning is a log record on stderr, separate from the
error event that may follow
([Errors in JSON Mode](../guides/user-manual.md#errors-in-json-mode)).

A write that is still refused at the end of the window fails the run with
`database is locked`, and a note on that error says how long it waited and
that nothing was written. Check as in step 1, then resume the run. A run
that failed this way while its source was still being read, or before it
recorded any work, is refused by the resume check with the reason, as for
any other failure at that point: start a fresh run. The
heartbeat of a run, best-effort coordination events and the web sign-in
audit do not wait this long: they ask once, with the 5-second timeout of the
connection.

If the web service is stopped while the database has been stuck for more
than about 30 seconds, the service is ended hard, because it gets 30 seconds
to stop. A Landscape write that was waiting for the lock had written
nothing. A ledger step that was waiting to be repeated had saved nothing;
a step that was waiting for its confirmation may or may not be saved, and
the takeover or resume reads the ledger and decides. The run continues by
takeover or resume, as after any other process death, and the rules above
for a run whose source was not read to its end apply.

## Prevention

To reduce resume scenarios:

1. **Keep checkpoints enabled.** A resume needs one. The frequency does not
   decide which rows a resume repeats, because finished rows are recorded with
   the output write itself:
   ```yaml
   checkpoint:
     enabled: true
   ```

2. **Monitor pipeline processes** with health checks

3. **Use restart policies for long-running services**. Restarting a batch
   `run` command starts a new run:
   ```yaml
   services:
     elspeth:
       restart: on-failure:3
   ```

---

## See Also

- [Incident Response](incident-response.md) - For investigating root cause
- [Scheduler Lease Recovery](scheduler-lease-recovery.md) - For diagnosing stuck `leased` work items, SCREAM invariants, and lease-expiry churn before invoking `elspeth resume`
- [Configuration Reference](../reference/configuration.md#checkpoint-settings) - Checkpoint configuration
