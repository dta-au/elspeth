# Runbook: Database Maintenance

Maintain the Landscape audit database and payload store without damaging
ELSPETH's audit evidence.

## When To Use

- The Landscape database is growing quickly.
- Query performance has degraded.
- Payload storage is approaching capacity.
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

Confirm `landscape.url` and the run ID first. Substitute the configured SQLite
path for `runs/audit.db` throughout. The CLI default is `data/audit.db`.
Use read-only access for inspection. Stop if the file is missing.

SQLite database size:

```bash
ls -lh runs/audit.db
```

Core row counts:

```bash
sqlite3 -readonly runs/audit.db "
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
sqlite3 -readonly runs/audit.db "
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

## Payload Retention

ELSPETH currently removes no stored payload files, on local or shared storage.
Disk use grows as runs and reviews add files. Cleanup will follow separately.
Disable scheduled `elspeth purge` and `elspeth reconcile-payloads` jobs.
Both commands refuse with exit 2, including with `--managed`.

Monitor the configured payload folder and free space on its volume. For
the default CLI path, run `du -sh .elspeth/payloads` and
`df -h .elspeth/payloads`. For shared storage also check the provider's
usage and quota. Track growth between runs and alert while there is still
time to expand storage.

**Never delete individual files by hand.** Runs can share the same file.
A recorded hash cannot restore its contents. Keep the folder with its
database in a [matched backup](backup-and-recovery.md).
If an active run finds a registered file missing after retries or damaged,
look in `run_coordination_events` for one `payload_missing` or
`payload_damaged` entry per run, digest and failure kind.

### Enroll before first use

Use one Linux host with persistent local ext4, XFS or Btrfs storage.
Shared storage is excluded. In a container, mount a local volume for the
payload folder. Enrollment requires `/proc` and refuses the container's
own layer (`overlay`). Use a fresh file-backed SQLite database
(`synchronous=FULL`) or, for CLI only, an empty PostgreSQL database that meets the
[commit requirements](#commit-requirements). Validate the release on both
databases before deployment. This procedure does not cover standby promotion.

Stop all clients and schedules. Preserve old databases and payloads with
their original application. Enrollment cannot adopt an existing installation.
For Web, follow the [managed systemd procedure](../../deploy/linux-systemd/README.md)
instead of running CLI enrollment. For a CLI-only installation, follow these steps.

1. Prepare pipeline settings with an explicit `landscape.url`. For PostgreSQL
   also set `landscape.backend: postgresql`. Only `sslmode`, `sslrootcert` and
   `connect_timeout` are accepted as PostgreSQL query parameters. Omit query
   parameters for SQLite and use a disk path without the `file:` prefix.
   Use a separate empty or absent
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
sqlite3 -readonly runs/audit.db "PRAGMA integrity_check;"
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

Check table and total relation sizes:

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
| SQLite integrity check | Before/after maintenance | `sqlite3 -readonly runs/audit.db "PRAGMA integrity_check;"` |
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
3. Check [payload storage use](#payload-retention).
4. Extend storage or move backups. Keep enrolled paths and store identities intact.
5. Vacuum only after supported deletion.

## See Also

- [Backup and Recovery](backup-and-recovery.md)
- [Incident Response](incident-response.md)
- [Configuration Reference](../reference/configuration.md#landscape-settings-audit-trail)
