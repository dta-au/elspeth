# Runbook: Database Maintenance

Maintain the Landscape audit database and payload store without damaging
ELSPETH's audit evidence.

## When To Use

- The Landscape database is growing quickly.
- Query performance has degraded.
- Payload storage is approaching retention or capacity limits.
- A deployment needs pre-maintenance backup and verification.
- Historical audit evidence needs a retention decision.

## Before Any Maintenance

1. Stop active writers or confirm the target database is a restored copy.
2. Back up the database and payload store. For enrolled deployments stop
   every client and preserve the full matched recovery set.
3. Confirm legal/compliance retention requirements.
4. Record any accepted audit limitation before deleting evidence.

See [Backup and Recovery](backup-and-recovery.md) for backup commands.

## Assess Current State

SQLite database size:

```bash
ls -lh runs/audit.db
```

Core row counts:

```bash
sqlite3 runs/audit.db "
  SELECT 'runs' AS table_name, COUNT(*) AS row_count FROM runs
  UNION ALL SELECT 'rows', COUNT(*) FROM rows
  UNION ALL SELECT 'tokens', COUNT(*) FROM tokens
  UNION ALL SELECT 'token_outcomes', COUNT(*) FROM token_outcomes
  UNION ALL SELECT 'node_states', COUNT(*) FROM node_states
  UNION ALL SELECT 'calls', COUNT(*) FROM calls
  UNION ALL SELECT 'artifacts', COUNT(*) FROM artifacts;
"
```

Runs by date:

```bash
sqlite3 runs/audit.db "
  SELECT DATE(started_at) AS run_date, COUNT(*) AS run_count
  FROM runs
  GROUP BY DATE(started_at)
  ORDER BY run_date DESC
  LIMIT 30;
"
```

PostgreSQL table sizes:

```bash
psql -d elspeth -c "
  SELECT
    schemaname,
    tablename,
    pg_size_pretty(pg_total_relation_size(schemaname || '.' || tablename)) AS size
  FROM pg_tables
  WHERE schemaname = 'public'
  ORDER BY pg_total_relation_size(schemaname || '.' || tablename) DESC;
"
```

## Commit requirements

ELSPETH continues only after the Landscape server has stored a commit durably.
It reads the settings below on its own connection before every payload ledger
or journal write. If the server does not meet them, ELSPETH refuses to start a
run, and the message names each setting with its observed and required value.
The Sessions database has no such check.

| Setting | PostgreSQL | Aurora PostgreSQL |
|---------|------------|-------------------|
| `synchronous_commit` | `on`, `remote_apply`, `remote_write` or `local` | `on` |
| `fsync` | `on` | Not checked: storage acknowledges the commit |
| `full_page_writes` | `on` | Not checked: storage acknowledges the commit |
| `pg_is_in_recovery()` | `false`: connect to the primary | `false`: connect to the writer |

Check them with the runtime role and URL, because a role or database default
can differ from the server's setting:

```sql
SELECT current_setting('fsync'), current_setting('full_page_writes'),
       current_setting('synchronous_commit'), current_setting('synchronous_standby_names'),
       pg_is_in_recovery(),
       pg_catalog.to_regprocedure('pg_catalog.aurora_version()') IS NOT NULL
         OR current_setting('apg_enable_batch_mode_function_execution', true) IS NOT NULL AS aurora;
```

The last column selects the rules: `true` means the Aurora PostgreSQL column of
the table applies, `false` the PostgreSQL column.

The web deployment checks of `elspeth doctor` report the same result as
`landscape_commit_route`.

**Standbys and failover.** On PostgreSQL a commit is durable on the primary.
ELSPETH does not confirm that a standby has it, so work it already treated as
confirmed can be missing after a standby takes over:

- With an asynchronous standby, or with `synchronous_commit=local` even when
  standby names are set, any of the most recent commits can be missing. They
  never waited for a standby.
- With standby names set and `remote_write`, `on` or `remote_apply`, a commit
  waits only for as many standbys as the setting asks for. It can be missing
  on every other standby, and on all of them if its wait was cut short.
- A standby that confirmed the commit has stored it with `on` or
  `remote_apply`. With `remote_write` it has received the commit but may not
  have stored it, and can lose it if it fails as well.

The missing commits can hold run status and results, row, node and call
records, payload ledger records and the receipts of change journal entries.
A sink can already have delivered output whose audit record is lost, and a
repeated run delivers it again. After a failover, compare the latest sink
output and the change journal, if enabled, with the audit before you repeat
any work. Do not use `local` where a standby may take over and this loss is
not acceptable.

**Payload removal.** On PostgreSQL, purge refuses to start while
`synchronous_standby_names` is set, because a removed file cannot be restored
if a failover loses the record of its removal. `reconcile-payloads --delete`
is refused for the same reason, after it has counted the files and you have
confirmed. On Aurora the setting has no effect on either command.

An unfinished purge keeps content reserved. A run that writes the same bytes
waits, and ends as failed when nothing works on the purge for about 30
seconds. Finish a pending purge before you set standby names. If the names are
already set, start purge once: before it refuses, it gives the reserved
content back and removes nothing. The message says whether that is complete.
If it is not, repeat the command. If the second message is the same, use the
steps below: a group with very large files may not fit into the time of one
command.

Some content cannot be given back: another part of its group was already
removed, the result of a removal is not known, or its file is missing or
changed after an earlier attempt. The message then counts the payloads that
stay held.

To release what is still held:

1. Empty `synchronous_standby_names` and reload the server.
2. Repeat purge until it exits 0. See
   [Interpret progress and retry](#interpret-progress-and-retry) for a removal
   whose result is not known and for quarantined content.
3. Set the standby names again.

## Payload Retention

Purge runs only on request. **Finish pending exports first.** Once purge marks
an expired run, you cannot resume it, copy payloads for replay or verification,
or restart its audit export. You may need to rerun from the original source.
The mark persists even if another run protects the same bytes. Purge covers
only the registered Landscape parent store, including expired staging work.
It excludes separate share grants and library storage. Never delete files by
hand or target the `shares/` or `library/` directories separately.

**Shared network storage in 0.8.21.** When the payload folder is on shared
network storage such as Amazon EFS or Azure Files, neither
`elspeth --managed purge` nor `elspeth --managed reconcile-payloads` removes
a payload file. Each command, with or without `--dry-run` or `--delete`,
stops with exit code 1 and the message `A managed store needs local ext4,
XFS or Btrfs storage. The mount that was checked is <type>` (for example
`nfs4`), and changes no file and no record. The payload folder there keeps
every file it receives and grows with each run, so plan its space and watch
its use. Runs and their results are not affected. Removal on shared network
storage is planned for 0.8.22.

### Enroll before first use

Use one Linux host with persistent local ext4, XFS or Btrfs storage.
Shared storage is excluded. In a container, mount a local volume for the
payload folder: the container's own layer (`overlay`) is refused. Purge needs
`/proc` and no `/etc/machine-id`. Use a fresh file-backed SQLite database
(`synchronous=FULL`) or, for CLI only, an empty PostgreSQL database that meets
the [commit requirements](#commit-requirements) and has an empty
`synchronous_standby_names`. Require release validation on both databases
before deployment. This procedure does not cover standby promotion.

Stop all clients and schedules. Preserve old databases and payloads with
their original application. Enrollment cannot adopt an existing installation.
For Web, follow the [managed systemd procedure](../../deploy/linux-systemd/README.md)
instead of running CLI enrollment. For a CLI-only installation, follow these steps.

1. Prepare pipeline settings with an explicit `landscape.url`. For PostgreSQL
   also set `landscape.backend: postgresql`. Use a separate empty or absent
   `payload_store.base_path` with `payload_store.backend: filesystem` and
   `shared: false`. SQLite files and sidecars must be absent. Ensure the
   operator can read and sync each ancestor directory.
2. Create a permanent, private operator-controlled directory outside the data
   and backup trees. In the launch environment set `ELSPETH_ACTIVATION_RECORD`
   to an absolute path for a new record there, `ELSPETH_ACTIVATION_DEPLOYMENT`
   to a unique ID (1–64 ASCII letters, digits, underscores or hyphens) and
   `ELSPETH_ACTIVATION_GENERATION` to `1`. Managed commands skip dotenv files.
3. Run `python -m elspeth.enroll --settings settings.yaml` once, offline.
   If interrupted or refused, preserve everything offline for inspection.
   Never edit the record or retry against partial state. After success use
   the same environment and working directory for all clients, including
   `elspeth --managed run --settings settings.yaml --execute`.

### Preview and confirm

Use the enrolled environment and pipeline settings matching the exact
Landscape and payload root. The shell commands below are for CLI installations.
For Web use the [service-account commands](../../deploy/linux-systemd/README.md#payload-maintenance)
for both preview and execution.
**Stop all managed clients before SQLite preview**, including Web. Inspection
requires a clean shutdown of every enrolled SQLite database. A journal, a
nonempty WAL or an incomplete WAL/SHM pair prevents preview. Preserve all
sidecars. If preview reports a busy deployment, wait for a clean shutdown
and repeat the same command. If it still refuses, investigate the database
state before proceeding. PostgreSQL-only previews and confirmed purge
can run with other clients connected.

```bash
elspeth --managed purge --settings settings.yaml --dry-run
```

Preview reports one page of eligible associations and unfinished work.
It neither changes data nor predicts physical removals. Each invocation
uses database time minus [`payload_store.retention_days`](../reference/configuration.md#payload-store-settings)
(default 90). Eligible runs must have finished strictly before that cutoff.
To override it, supply the same positive `--retention-days N` on preview
and execution. Pending work keeps its original cutoff.

```bash
elspeth --managed purge --settings settings.yaml
```

Confirm at the prompt or add `--yes` for preapproved execution. Do not combine
`--yes` with `--dry-run`.

### Interpret progress and retry

Each confirmed invocation first checks retained payload references in a
read-only database snapshot. Allow extra time for this check on large
stores. It finishes before the first batch starts. Purge rechecks current
ownership and protection as it works, including claims made during the scan.

A confirmed purge does not end a run that is executing. A run that stores
content which only expired runs hold records its own claim on it before it
uses it, and the purge leaves claimed content in place. If the removal has
already begun, the run logs one warning, waits for as long as the purge works
on it, however long that takes, and then stores the content again. The run
stops only when for 30 seconds nothing has shown that the removal goes on: its
records do not change, the process that began it has ended, and no removal
holds the payload folder's lock. The error then names the command to run
again. Nothing false is recorded. Run that command, then resume the run if it
had finished reading its source, otherwise start it again. A first Ctrl-C
asks a waiting run to stop after its wait; a second one ends it at once.

Content of a start that was given up before its run began, and of a closed
share, has no retention period and is normally removed by the next purge. It
stays while a run or other holder is live that started before the content was
given up (or less than five minutes after it), because that run may have
stored the same content and not recorded it yet. Purge skips it and does not
report it as a failure. Expired content that is linked to it, as the output
and the input of one source load are, waits with it; other expired content is
removed. The first purge after that run has ended removes both.

Do not run a purge while a run is suspended (its process stopped, or its host
asleep). After about five minutes without a heartbeat such a run no longer
counts as live.

Compare retirements with physical removals, already absent files and logical
completions. Advisory waits (120 ms for writers, 300 ms for purge) can lead
to database arbitration. Purge preference lasts up to 10 seconds with a 5-second
cooldown. A pass allows up to 10 batches. Each batch has a 10-second work
budget and up to 10 removal attempts, or 2 during fallback. Finalizing a
request can take longer. Advisory fallback alone does not mean failure.

- If the JSONL change journal is enabled, a confirmed purge uses the
  configured recovery policy. Preview leaves pending journal entries
  untouched. A database change can commit before its journal entry is
  delivered. Restore journal access and check the audit before retrying.
  With strict delivery enabled, pending entries must be recovered before
  the next purge can retire more payloads.
- Partial progress exits 1. Save the output and check the audit. Pending
  members can defer writers of the same bytes even after a clean close.
  For ordinary deferrals or a budget stop, resolve holds and repeat the
  preview and purge. Ctrl-C requests a stop at a safe boundary.
- For repeated PostgreSQL contention, check the blocking session in
  `pg_stat_activity`. A server waiting to send results to a stalled client
  (`ClientWrite`) can retain its lock beyond the statement and idle
  timeouts. Coordinate recovery with the client owner and database operator.
  Verify that the lock has cleared and inspect the recorded progress before
  retrying. A timeout alone says nothing about a prior removal.
- For quarantine or unconfirmed closure or transfer, check the exact records
  in the audit before proceeding. For an unresolved issuance, keep the
  affected work blocked. Record the root, group, epoch, executor and issuance
  IDs. Recovery requires proof that the executor exited and proof of the
  request's disposition. Waiting or retrying cannot establish either.
- Before a [managed restore](backup-and-recovery.md#restore-an-enrolled-sqlite-deployment),
  verify that every purge epoch closed. An earlier executor can leave an
  OPEN epoch even without an issuance ID. Keep the deployment offline for
  operator investigation if this blocks restore. A successful later purge,
  another executor's close or elapsed time cannot establish that the earlier
  executor stopped.

### Remove files that no record accounts for

A run that stops unexpectedly can leave a payload file, or a temporary file,
that no ledger record names. Purge starts from ledger records, so it does not
find these files. `reconcile-payloads` lists them and, on request, removes
them. It uses the enrolled environment and settings described above and
requires local storage. Do not delete such files by hand.

The database and the payload folder must come from the same backup moment.
After a point-in-time recovery of the database alone, the database does not
know the payloads recorded since that point, and their files look unrecorded.
Restore both from one backup set before you use `--delete`. Before you
resume or start runs on a restored database, be sure that you will not go
back to the newer one: from then on the restored database is the one in use,
and files of the lost period count as leftovers for it.

After you restore a database from a backup, do not run this command with
`--delete` until you have decided never to go back to the newer copy. The
same holds for a copy of a database that points at the payload folder still
in use by the original. An older copy cannot know the payloads that the
newer one has recorded, and the command protects them in two ways only:

- If any unrecorded file is newer than every run recorded in the database,
  `--delete` removes nothing, prints the number of such files and the newest
  file time, and exits 1. This is how a payload folder looks to an older copy
  of its database. If you are sure that this is the newest copy, repeat the
  command with `--database-is-current`. `--yes` does not imply that option.
- The line before the question always gives the number of files that no
  recorded run explains and says to continue only if this is the newest copy
  of the database.

Known limit: a run that was executing when the backup was taken covers the
time up to its last heartbeat deadline plus five minutes, about 380 seconds
after the backup moment with the default settings. A payload that the newer
copy recorded in that time, or that a run wrote before the backup and
recorded after it, cannot be told from a leftover in the older copy. If no
later file shows that the copy is older, `--delete` on the older copy removes
such a file after the confirmation. The period is not shortened, because a
run that stops unexpectedly leaves its files in the same period.

Known limit in 0.8.21: neither the report nor `--delete` is available for a
payload folder on shared network storage such as Amazon EFS or Azure Files,
and neither is the managed purge. The command stops with a message that it
needs local ext4, XFS or Btrfs storage. On such storage expired payload
files and unrecorded files stay in place. They use space and do not affect
results. Removal on shared network storage is planned for the next release.

```bash
elspeth --managed reconcile-payloads --settings settings.yaml
```

Without `--delete` the command reports and changes nothing. **Stop all
managed clients before a SQLite report**, as for a purge preview. The output
holds digests, names and counts, never file content. At most 100 detail lines
are printed; the counts cover every entry.

- `Leftover file` and `Leftover temporary file`: no ledger record names the
  file and it is old enough to remove. A file whose record says that it was
  deleted counts as a leftover too. A removal that is stopped before it was
  requested leaves the file as it was, and the next command lists it again.
- `Too recent, left`: no record names the file, but it changed within the
  minimum age. The default is 24 hours; set `--min-age-hours N` (1 or more).
  The age is taken from the later of the file's content and status change
  times, so every file is recent for that long after a restore.
- `Left for a live run`: the file is old enough, but a run or other holder
  that is still live in this store started before the file's time, less a
  six-minute margin (one minute because a run can reuse a file written up to
  a minute before it started, five for clocks), and may have written it
  without recording it yet. A provider batch job can hold such a file for
  hours. The file is listed and left, and this is not a failure. The summary
  gives the time at which the oldest live run or holder started. Run the
  command again after it ends.
  A run counts as live while it is running and its leader or another of its
  workers has renewed its heartbeat within the last five minutes; a staging
  reservation or share counts until five minutes after its expiry. A run
  whose worker stopped without closing it therefore stops holding files
  about five minutes after its last heartbeat deadline, with no further
  action. If that worker was only stalled and later continues, its run stops
  with an error at the first row whose file was removed, and nothing false is
  recorded. Then resume the run if it had finished reading its source when
  it stopped; otherwise start it again. Either way it stores the bytes
  again.
- `No run on record at its time, left`: the file is old enough, but its time
  falls in no period in which a run recorded in this database was executing
  (for each worker that executed the run, from its registration to its own
  last heartbeat deadline, with five minutes on each side; a worker that only
  exported, cancelled or finalized a run does not count). Nothing that this database knows wrote the file, so
  the command never removes it. It counts such files, says so in every
  output, and does not treat them as a failure. Check that the database and
  the payload folder come from the same backup moment. The same line appears for every file after the folder
  alone is restored or copied, because that sets new file times. Such files
  are then also newer than every run on record, so `--delete` needs
  `--database-is-current` there.
- `Not recognised, left`: any other name, including links, files with more
  than one name, and folders such as `shares/` and `library/`. These are
  never opened, followed or removed. The command covers the registered
  payload folder only; it does not look inside `shares/` or `library/`.
  When one database serves more than one store, the command lists the store
  whose payload folder the settings name, and counts only the runs of that
  store. It offers nothing of another store for removal.
- A file is recognised by its name. A file that has a payload's name and
  other content, and that no record names, is listed and removed as a
  leftover file.
- A file with a ledger record is counted and left to purge. A temporary file
  that a record names is counted and left to its own cleanup.

```bash
elspeth --managed reconcile-payloads --settings settings.yaml --delete
```

The command first counts the folder and then prints one line with the
database, the payload folder, the number of files that can be removed, their
total size and their oldest and newest file time, and the number of files
that no recorded run explains. The line says to continue only if this is the
newest copy of the database, because files that a newer copy has recorded
would be lost. Check that line, then confirm at the prompt or add `--yes`
(the line is printed either way). `--yes` and `--database-is-current` need
`--delete`. A removal that stops while it is still counting the folder says
that nothing was removed. Removal can run with other clients connected. File
times come from this host's clock and run times from the database clock. If
the two differ by more than five minutes, the command stops and changes
nothing: correct the clocks and run it again. Each file is decided again in
the database when it is removed, with the lock, the recount and the records
that purge uses. A file that a run has recorded since the listing is kept and counted
under `Kept because a run recorded them`; this is not a failure. A run that
stores the same bytes while their removal is in progress logs one warning,
waits for as long as this command works on it, and then stores the bytes
again. One removal normally takes a tenth of a second. If this command was
killed before it finished the removal, the run stops after about 30 seconds
with an error (it is the run that stops, not one row), and nothing false is
recorded. The error names the command to run again. When that command has
finished the removal, resume the run if it had finished reading its source
when it stopped, which a source with `snapshot_for_resume: true` has once its
snapshot is sealed. Otherwise
`resume` refuses with `source lifecycle is incomplete`, as it does for any
run that stopped while reading its source: start the run again. While the
removal is unresolved, a resumed or new run that stores the same bytes stops
again in the same way and loses nothing. See the
[resume runbook](resume-failed-run.md).

The command finishes the one file it has begun before it returns, also when
it meets contention or cannot confirm a commit: it keeps trying for up to 30
seconds and takes no new file in that time. If that also ends, the summary
names the file, and until the command has run again a run that stores the
same content stops as described above. Run the command again at once.

Never put `--database-is-current` into a scheduled job or a script. It is a
statement by an operator about one database at one moment. With the option
given, the line before the question also gives the number and the newest
time of the files that are newer than every recorded run.

A file that is in the folder again after the database has recorded its
removal (for example after the folder was restored from a backup) is used by
no run on record. This command treats it like any other leftover file, under the
same rules on its time. While an open quarantine names it, it stays.

- Each removed file has the same audit records as a purged one: a reconcile
  group, a reservation, an issuance and a `DELETED` digest. Each removed
  temporary file has two decision events under the printed audit operation
  ID: one before the removal and one with its result.
- The command works through the folder in pages and takes the purge lock
  only for a page that has something to remove. Ctrl-C requests a stop at a
  safe boundary. It is safe to stop and to repeat: the next invocation first
  finishes work that an earlier one recorded. Ctrl-C, a termination signal
  and a lost terminal (SIGHUP) are all handled this way, for purge too.
- Partial progress exits 1. For contention or a stop, run the command again.
  For quarantine or an unresolved issuance, follow the purge guidance above.
  A process that is killed after it records a removal request and before it
  records the result leaves an unresolved issuance, as a killed purge does.
  So does a removal that the storage answers with an input/output, busy or
  no-space error. What happened: the removal was requested and its result is
  not known, so the file may or may not be there. The command then reports
  `unresolved 1` and exits 1 on every run, does not decide that file again,
  and a run that stores the same bytes stops with an error that points here.
  The summary names the file. What to do: do not
  remove the file by hand; correct the storage fault and follow the purge
  guidance above for an unresolved issuance.
- A temporary file whose removal fails is counted under `failed`, its result
  is recorded, and the next invocation decides it again.
- A purge or a second `reconcile-payloads` on the same store at the same time
  is safe: each file is removed once. One of the two can stop with a message
  that a record changed while it was working. Nothing is wrong with the
  store. Run that command again when the other has ended.
- The live runs and the file's time are read just before each file's
  removal is recorded, and not again at the removal itself, which follows
  within the purge time limit of ten seconds and normally within a tenth of
  a second. A run that reuses the file inside that moment waits for the
  removal and stores the content again, or records the file first, and then
  the command leaves it.
- Do not run the removal while a run is suspended (its process stopped, or
  its host asleep). After about five minutes without a heartbeat such a run
  no longer counts as live.
- A shard folder that a group or others can write to stops the command
  before it enters that folder. The message names such folders. Make each
  one private to the service user (mode 0700) and run the command again.

## Audit Database Retention

Do not hand-delete rows from Landscape tables as routine maintenance. Landscape
uses composite keys, partial indexes, cross-table evidence, and Tier-1 integrity
assumptions; ad hoc deletes can produce a plausible but false audit story.

If an environment must retire audit database records, create a dedicated
retention procedure that:

- states the legal retention basis
- snapshots the full database before deletion
- runs against a restored copy first
- proves foreign-key integrity after deletion
- proves token-outcome completeness after deletion
- records any accepted audit limitation in release or incident evidence

Use [Token Outcome Assurance](../contracts/token-outcomes/README.md) to verify
token lifecycle integrity after any retention migration.

## Vacuum And Analyze

Run these after supported maintenance operations.

SQLite:

```bash
sqlite3 runs/audit.db "PRAGMA integrity_check;"
sqlite3 runs/audit.db "VACUUM;"
sqlite3 runs/audit.db "ANALYZE;"
```

PostgreSQL:

```bash
psql -d elspeth -c "VACUUM ANALYZE;"
```

## PostgreSQL-Specific Checks

Check connection count:

```sql
SELECT count(*) FROM pg_stat_activity WHERE datname = 'elspeth';
```

Check bloat/table size:

```sql
SELECT
  schemaname,
  tablename,
  pg_size_pretty(pg_total_relation_size(schemaname || '.' || tablename)) AS total_size,
  pg_size_pretty(pg_relation_size(schemaname || '.' || tablename)) AS table_size
FROM pg_tables
WHERE schemaname = 'public';
```

Reindex only during a planned maintenance window:

```bash
psql -d elspeth -c "REINDEX DATABASE elspeth;"
```

## Historical Semantic Boundary

Runs created before the rows-routed counter split and before ADR-019's two-axis
terminal model require date/commit-context qualification. Do not interpret old
single-axis `routed` evidence as if it used the current
`TerminalOutcome`/`TerminalPath` model.

If old Landscape data must be preserved for audit, retain the database snapshot
and document the limitation rather than migrating it silently.

## Maintenance Schedule

| Task | Frequency | Command |
|------|-----------|---------|
| Check database size | Weekly | `ls -lh runs/audit.db` |
| Check row counts | Weekly | Core row-count SQL above |
| Check payload store size | Monthly | `du -sh .elspeth/payloads` |
| SQLite integrity check | Before/after maintenance | `sqlite3 runs/audit.db "PRAGMA integrity_check;"` |
| SQLite vacuum/analyze | After supported deletion | `sqlite3 runs/audit.db "VACUUM; ANALYZE;"` |

## Troubleshooting

### Database Locked

```bash
fuser runs/audit.db
```

Wait for the active writer to finish. Kill a process only under incident
response procedure.

### Slow Queries

1. Run `ANALYZE`.
2. Check query plans.
3. For PostgreSQL, inspect table size and indexes.
4. For SQLite, consider whether the workload should move to PostgreSQL.

### Disk Full

1. Stop active writers.
2. Take a backup if possible.
3. Do not delete payload files by hand. Review [payload retention](#payload-retention).
4. Extend storage or move backups. Keep enrolled paths and store identities intact.
5. Vacuum only after supported deletion.

## See Also

- [Backup and Recovery](backup-and-recovery.md)
- [Incident Response](incident-response.md)
- [Configuration Reference](../reference/configuration.md#landscape-settings-audit-trail)
