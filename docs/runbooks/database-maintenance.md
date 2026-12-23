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
if a failover loses the record of its removal. On Aurora the setting has no
effect on purge.

An unfinished purge keeps content reserved. A run that writes the same bytes
is then refused and ends as failed. Finish a pending purge before you set
standby names. If the names are already set, start purge once: before it
refuses, it gives the reserved content back and removes nothing. The message
says whether that is complete. If it is not, repeat the command. If the second
message is the same, use the steps below: a group with very large files may not
fit into the time of one command.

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

### Enroll before first use

Use one Linux host with persistent local ext4, XFS or Btrfs storage.
Shared storage is excluded. Use a fresh file-backed SQLite database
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
