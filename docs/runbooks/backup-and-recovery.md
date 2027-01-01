# Runbook: Backup And Recovery

Back up and restore ELSPETH as a recovery set. Landscape audit data is the
authoritative audit record. A Web deployment also has independent Sessions metadata,
managed blobs, payload objects and, for local authentication, `auth.db`.
Restoring only one member can produce a structurally valid but semantically
inconsistent service.

For an [enrolled deployment](database-maintenance.md#enroll-before-first-use),
drain all clients and storage requests before taking a matched backup or
restoring it. Keep the permanent control directory and operator generation
pin outside the recovery set. **Before moving any installed component**,
follow [Restore an enrolled SQLite deployment](#restore-an-enrolled-sqlite-deployment).
Keep the deployment offline until all matching components have been verified
and activated together. Never re-enroll restored stores.

This runbook supplies safe local SQLite and filesystem mechanics. Managed
PostgreSQL snapshots, object storage, secret stores and cross-service recovery
remain deployment procedures. Record those procedures, owners and tested
recovery points in the controlled deployment copy of the
[incident-response and continuity assessment](../security-assurance/13-incident-response-and-continuity.md).

## Recovery Set

| Component | Runtime location | Restore relationship |
|-----------|------------------|----------------------|
| Landscape | CLI `landscape.url`; Web `landscape_url` or `<data_dir>/runs/audit.db` | Payload references and run evidence must agree with the payload store |
| CLI JSONL change journals | Each explicit `landscape.dump_to_jsonl_path` or derived destination | Match the files to Landscape's receipts and pending batches at the same offline recovery point |
| Payload store | CLI `payload_store.base_path`; Web `payload_store_path` or `<data_dir>/payloads`, including its `shares/` and `library/` subtrees | Content-addressed run bytes referenced by Landscape, share snapshots/files and published library YAML referenced by Sessions; restore `library/` to keep published entries forkable |
| Sessions | Web `session_db_url` or `<data_dir>/sessions.db` | Blob metadata, identities, sessions and Composer state |
| Managed blobs | `<data_dir>/blobs` | Files whose paths, sizes and hashes are held in Sessions |
| Local credentials | `<data_dir>/auth.db` when local authentication is enabled | Separate credential database; never infer it from Sessions |
| Configuration and keys | Deployment-owned | Required to interpret encrypted databases, signatures and providers |
| Outputs and external stores | Deployment-owned | Include when they are authoritative or cannot be regenerated |

Online backups of separate databases are individually consistent; they are not
an atomic cross-store snapshot. Before taking a matched Web backup, resolve
any interrupted session archives. Files in `<data_dir>/.archive_quarantine`
are outside the blobs tree. Stop all writers before backup or restore
and record the selected backup identifiers, timestamps, application revision,
configuration revision and the intended recovery point for every member.

After stopping the writers, check each SQLite database before you copy it.
Set `DB_PATH` to its resolved path:

```bash
sudo test -f "${DB_PATH:?}"
if sudo fuser -v "$DB_PATH"; then
  echo 'Stop. A process still has this database open.' >&2
fi
```

Continue only when no process is listed for any of them. For new staging stores see
[staging session database recreation](staging-session-db-recreation.md).

## Resolve Active Targets

Do not copy the example paths below into a deployment without first resolving
the live configuration. For a CLI settings file:

```bash
python - <<'PY'
from pathlib import Path
from elspeth.config_loading import load_settings
from elspeth.contracts.database_url import parse_database_url

settings = load_settings(Path("settings.yaml"))
target = parse_database_url(settings.landscape.url)
if target.get_backend_name() == "sqlite":
    print(f"landscape_db={Path(target.database).resolve()}")
else:
    print(f"landscape_host={target.host} port={target.port} database={target.database}")
print(f"payload_root={settings.payload_store.base_path.expanduser().resolve()}")
PY
```

In the running Web environment, `WebSettings.get_landscape_url()`,
`get_session_db_url()`, `get_payload_store_path()` and `data_dir` are the
authorities. Record their sanitized values without printing passwords. Confirm
that each local path is absolute and each database dialect matches the command
you are about to run. Use distinct shell variables such as:

```bash
export PROFILE=web-local
export DATA_DIR=/var/lib/elspeth
export LANDSCAPE_DB=/var/lib/elspeth/runs/audit.db
export PAYLOAD_ROOT=/var/lib/elspeth/payloads
# Web only
export SESSION_DB=/var/lib/elspeth/sessions.db
export BLOB_ROOT=/var/lib/elspeth/blobs
```

These shell variables are operator inputs. Set `PROFILE` in the backup
and recovery shells to `cli`, `web-local` (local credentials) or
`web-external` (external identity provider). For a CLI-only deployment
omit the Web variables and stage Landscape, payloads and any change journals.
Keep the same profile throughout recovery.

## CLI Change Journal Backup And Restore

If any CLI writer has used the [JSONL change journal](../reference/configuration.md#jsonl-change-journal),
include it even if the current settings disable it. SQLite's `-journal` file
is a different file. Neither a database backup nor a logical dump copies JSONL.

1. Stop all writers and journal publishers for the entire backup. Inventory
   each canonical destination, including earlier paths and worker files.
   Match them against the distinct `journal_owner` values in both
   `sidecar_journal_receipts` and `sidecar_journal_outbox`. Record the path
   mapping, latest receipt and pending batch IDs per owner with the backup.
2. Copy each file byte for byte and record its size and SHA-256. Protect
   these plaintext copies as sensitive data. Record an absent file explicitly
   if publication has never completed. A receipt requires its file even
   when the outbox is empty. Stop on missing evidence or an unknown owner.
3. On restore, stage the matching copies offline. Preserve all outgoing
   files, including newer or extra worker journals, in separate protected
   quarantine before replacement. Restore each original path or recorded
   absence. Never merge, truncate or reuse a newer file with older Landscape.
   Restore owner-only access for the writer and sync files and directories.
4. Before opening a writer, verify each installed file against the full
   backup digest and size, and compare the restored receipts and pending
   IDs with the inventory. Check each receipt's SHA-256 over its byte range
   (`start_offset` inclusive, `end_offset` exclusive) against `payload_sha256`.
   Account for any trailing bytes against the pending batches. Keep the
   deployment offline on a mismatch. Preserve the originals for investigation.

After [recovery validation](#recovery-validation) and any required activation,
allow controlled writer recovery at each original destination with pending
work before accepting new CLI jobs. Verify delivery
by matching those batch IDs to receipts for the same owner and checking
their file ranges before admitting new work. A new worker path cannot drain
an old one. Never edit the outbox or receipts to force recovery.

## SQLite Backup

SQLite's backup command creates a self-contained database. Keep enrolled
deployments offline for the entire recovery set. Back up Landscape and Sessions
independently, and back up
`auth.db` when local authentication is enabled:

```bash
set -euo pipefail
case "$PROFILE" in
  cli|web-local|web-external) ;;
  *) echo 'Select the deployment profile before backup' >&2; exit 1 ;;
esac
BACKUP_DIR=/backups/elspeth/20261001T020000Z
mkdir -m 0700 "$BACKUP_DIR"

sqlite3 -readonly "$LANDSCAPE_DB" ".backup '$BACKUP_DIR/landscape.db'"
if [[ "$PROFILE" != cli ]]; then
  sqlite3 -readonly "$SESSION_DB" ".backup '$BACKUP_DIR/sessions.db'"
fi
if [[ "$PROFILE" == web-local ]]; then
  sqlite3 -readonly "$DATA_DIR/auth.db" ".backup '$BACKUP_DIR/auth.db'"
fi

for backup in "$BACKUP_DIR"/*.db; do
  if ! integrity=$(sqlite3 -readonly "$backup" 'PRAGMA integrity_check;'); then
    rm -f -- "$backup-wal" "$backup-shm" "$backup-journal"
    exit 1
  fi
  # A read-only open of a self-contained backup in WAL journal mode can still
  # leave empty sidecars. They are not members of this backup artefact.
  rm -f -- "$backup-wal" "$backup-shm" "$backup-journal"
  [[ "$integrity" == ok ]]
done
```

If Landscape uses SQLCipher, use the deployment's approved SQLCipher-aware
backup command with the correct key. A plain `sqlite3` success is not evidence
that an encrypted database was backed up. Never print the key or place it in
the backup directory.

## Payload And Managed-Blob Backup

For PostgreSQL, run [the database backup](#postgresql-backup-and-restore-boundary)
first. Use the same `BACKUP_DIR` for the archives.
Archive the resolved roots, not hard-coded `data/` paths. Record a relative
file manifest and archive digest for each root. The following function stores
only the root basename, so restore can target any approved parent directory:

```bash
archive_tree() {
  local root=$1 archive=$2 manifest=$3 parent name archive_parent archive_name
  if [[ ! -d "$root" ]]; then
    printf 'tree root does not exist: %s\n' "$root" >&2
    return 1
  fi
  parent=$(dirname -- "$root")
  name=$(basename -- "$root")
  if ! (
    set -o pipefail
    cd "$root" || exit 1
    find . -type f -print0 | sort -z | xargs -0 -r sha256sum
  ) >"$manifest"; then
    return 1
  fi
  if ! tar -C "$parent" -czf "$archive" -- "$name"; then
    return 1
  fi
  archive_parent=$(dirname -- "$archive")
  archive_name=$(basename -- "$archive")
  if ! (cd "$archive_parent" && sha256sum "$archive_name" >"$archive_name.sha256"); then
    return 1
  fi
}

archive_tree "$PAYLOAD_ROOT" "$BACKUP_DIR/payloads.tar.gz" "$BACKUP_DIR/payloads.manifest.sha256"
if [[ "$PROFILE" != cli ]]; then
  archive_tree "$BLOB_ROOT" "$BACKUP_DIR/blobs.tar.gz" "$BACKUP_DIR/blobs.manifest.sha256"
fi
```

Copy settings and non-secret configuration separately. Store secret-bearing
environment files and database keys only in their restricted secret-management
system.

## PostgreSQL Backup And Restore Boundary

A Web deployment can have separate Landscape and Sessions PostgreSQL URLs.
Set `LANDSCAPE_DATABASE_URL` and, for Web, `SESSION_DATABASE_URL` to the
resolved connection details in libpq format (`postgresql://`, without a
SQLAlchemy driver suffix). Omit passwords from both URLs. Set `PGPASSFILE`
to the approved password file (mode `0600`). Stop writers and use a fresh directory:

```bash
set -euo pipefail
umask 077
case "$PROFILE" in
  cli|web-local|web-external) ;;
  *) exit 1 ;;
esac
BACKUP_DIR=/backups/elspeth/20261001T020000Z
mkdir -m 0700 "$BACKUP_DIR"
pg_dump --format=custom --dbname="$LANDSCAPE_DATABASE_URL" --file="$BACKUP_DIR/landscape.dump"
if [[ "$PROFILE" != cli ]]; then
  pg_dump --format=custom --dbname="$SESSION_DATABASE_URL" --file="$BACKUP_DIR/sessions.dump"
fi
if [[ "$PROFILE" == web-local ]]; then
  sqlite3 -readonly "${DATA_DIR:?}/auth.db" ".backup '$BACKUP_DIR/auth.db'"
  integrity=$(sqlite3 -readonly "$BACKUP_DIR/auth.db" 'PRAGMA integrity_check;')
  [[ "$integrity" == ok ]]
fi
```

For local sign-in, include `auth.db` even with managed snapshots. While offline,
[restore only the `auth.db` member](#restore-sqlite-safely) from the same recovery
point as the PostgreSQL databases and files. Verify sign-in before reopening.

Use managed-service snapshots or WAL/PITR when they are the deployment's
recovery authority. Restore logical dumps only into freshly prepared targets,
using `pg_restore --exit-on-error`, then restore ownership and runtime grants.
Select and record a coherent recovery point for both databases and their
filesystem/object-store members. PostgreSQL recovery is incomplete until the
deployment-specific procedure proves both targets and their cross-store data;
this generic runbook cannot choose provider snapshots, roles or encryption
keys.

## Restore an enrolled SQLite deployment

This procedure covers file-backed SQLite only. The activation API refuses
PostgreSQL restore. Keep an enrolled PostgreSQL installation offline if it
requires recovery and consult the deployment's recovery authority.

1. Stop every managed client and exclude all other access. Keep the outgoing
   Landscape, sidecars, payload root and control directory in place.
   Check that all storage requests have finished.
2. Select one verified offline backup. Check its provenance, database integrity
   and archive manifests. [Stage the trees](#restore-file-trees-safely) without
   moving installed files. Keep a separate, unchanged copy of the selected
   files and extracted trees for verification and retries. The example uses
   an unencrypted Web deployment with local authentication. Omit `auth` for
   other providers. For CLI only, keep just `landscape` and `payloads` in
   the `BackupSet` members below. Stage any JSONL files separately.
3. Use the release interpreter with the independently retained outgoing
   activation environment. The offline operator needs control-directory
   write access and access to the stores. For managed Web keep the control
   directory and record under the enrollment operator's ownership. Arrange
   temporary offline access to the data for that operator and restore the
   [Web ownership and access checks](../../deploy/linux-systemd/README.md#enroll-once-and-start)
   before launching clients. Use an authorised installer to
   preserve original ownership and modes. For SQLCipher, supply the approved
   passphrase privately and use SQLCipher-aware verification and installation.

Export `BACKUP_DIR` containing the self-contained database files and the
paths returned by `stage_tree` (`STAGED_PAYLOADS` and, for Web, `STAGED_BLOBS`)
to the interpreter. On retry, stage fresh copies from the same backup and
use the same backup ID and digests.

```python
import os
from pathlib import Path

from elspeth.core.payload_ledger.activation import BackupSet, component_digest
from elspeth.managed import activation_target

outgoing = activation_target()
passphrase = None
base = Path(os.environ["BACKUP_DIR"])
members = {
    "landscape": base / "landscape.db",
    "payloads": Path(os.environ["STAGED_PAYLOADS"]),
    "sessions": base / "sessions.db",
    "blobs": Path(os.environ["STAGED_BLOBS"]),
    "auth": base / "auth.db",
}
backup = BackupSet(
    backup_id="20261001T020000Z",
    **{role: component_digest(path) for role, path in members.items()},
)
```

Keep this Python process running throughout replacement. Wait for the first
prompt before touching any destination. A refusal before that prompt means
stop and investigate. At each prompt have the installer preserve the old
component in quarantine, install the selected copy at its enrolled path,
restore ownership and modes, and sync files and parent directories. Use
the [SQLite](#restore-sqlite-safely) and [tree](#restore-file-trees-safely)
instructions below one component at a time. Type the role only after durable
installation. At the Landscape prompt, also
[restore and verify the CLI change journals](#cli-change-journal-backup-and-restore)
before confirming Landscape. The API checks each listed component on
completion and again before activation. JSONL has no separate activation
role. Repeat the journal checks on retries and after a lost reply before
opening any writer.

```python
with outgoing.restore(backup, passphrase=passphrase) as operation:
    for role in members:
        if input(f"Confirm durable installation of {role} by typing its name: ") != role:
            raise SystemExit("Keep the deployment offline")
        operation.complete(role)
    successor = operation.activate()
print(successor.generation)
```

**Interrupted before activation.** Keep all clients stopped. Reopen
`outgoing.restore` with the original pin and identical backup. For a component
already installed and synced, confirm it in place with `complete(role)`.
Finish only missing or interrupted installations under the lock. Preserve
earlier quarantine copies. Never switch backups mid-restore.

**Activation may have succeeded but its reply was lost.** Leave all files
in place. Reconstruct only the selection above with the outgoing pin and
original backup, then run the following before any clients start.

```python
successor = outgoing.confirm_restored(backup, passphrase=passphrase)
print(successor.generation)
```

Confirmation rechecks the exact transition and installed components without
reinstalling them. On refusal keep everything offline. Only if you establish
that activation has not occurred may you resume the same interrupted restore
as described above. Investigate any mismatch before proceeding.

After a successful activation or confirmation, update the independent
`ELSPETH_ACTIVATION_GENERATION` to the returned value. Never derive the pin
from the activation record or restored files. Recheck ownership and access,
then continue with [recovery validation](#recovery-validation).

## Restore SQLite Safely

Stop every application, worker and maintenance process that can write any
member of the recovery set. Verify no process holds the target database or its
sidecars open. Treat `<db>`, `<db>-wal`, `<db>-shm` and `<db>-journal` as one
artifact set: committed rows can exist only in the WAL, and a stale WAL can be
validly replayed into an older copied main file.

For enrolled deployments call the function only for the requested role
inside the active restore context. Use the approved installation tool for
SQLCipher. The sequence after the function is for unenrolled deployments only.

The following function preserves the complete old artifact set, verifies the
selected self-contained backup in a fresh path and publishes it only after the
old main file and sidecars have been removed from the target namespace:

```bash
restore_sqlite() {
  local target=$1 backup=$2 label=$3 quarantine=$4 staged suffix integrity
  if [[ ! -f "$backup" ]]; then
    printf 'SQLite backup does not exist: %s\n' "$backup" >&2
    return 1
  fi
  if ! mkdir -m 0700 -p "$quarantine"; then
    return 1
  fi
  # Refuse reuse of a recovery ID/label: mixing a later main file with the
  # first attempt's WAL/SHM would destroy the evidentiary artifact set.
  if ! mkdir -m 0700 "$quarantine/$label"; then
    printf 'quarantine label already exists; choose a new recovery ID: %s\n' "$quarantine/$label" >&2
    return 1
  fi

  for suffix in '' -wal -shm -journal; do
    if [[ -e "${target}${suffix}" ]]; then
      if ! mv -- "${target}${suffix}" "$quarantine/$label/"; then
        return 1
      fi
    fi
  done

  if ! staged=$(mktemp "${target}.restore.XXXXXX"); then
    return 1
  fi
  if ! install -m 0600 -- "$backup" "$staged"; then
    return 1
  fi
  if ! integrity=$(sqlite3 -readonly "$staged" 'PRAGMA integrity_check;'); then
    rm -f -- "$staged" "$staged-wal" "$staged-shm" "$staged-journal"
    return 1
  fi
  # A self-contained backup can retain WAL journal mode. Even a read-only
  # integrity check may then create empty sidecars beside the staged file.
  rm -f -- "$staged-wal" "$staged-shm" "$staged-journal"
  if [[ "$integrity" != ok ]]; then
    rm -f -- "$staged"
    return 1
  fi
  if ! sync -f "$staged"; then
    rm -f -- "$staged"
    return 1
  fi
  if ! mv -- "$staged" "$target"; then
    return 1
  fi
  sync -f "$(dirname -- "$target")"
}

# Unenrolled deployments only
set -euo pipefail
RECOVERY_ID=20261001T041500Z
QUARANTINE="$DATA_DIR/recovery-quarantine/$RECOVERY_ID"
restore_sqlite "$LANDSCAPE_DB" "$BACKUP_DIR/landscape.db" landscape "$QUARANTINE"
if [[ "$PROFILE" != cli ]]; then
  restore_sqlite "$SESSION_DB" "$BACKUP_DIR/sessions.db" sessions "$QUARANTINE"
fi
if [[ "$PROFILE" == web-local ]]; then
  restore_sqlite "$DATA_DIR/auth.db" "$BACKUP_DIR/auth.db" auth "$QUARANTINE"
fi
```

Restore the deployment's required owner/group and final file mode before
starting a service. Keep the quarantine directory until recovery acceptance;
it is incident evidence and includes any pre-restore WAL-only state.

## Restore File Trees Safely

Do not extract an unexamined archive into `/` or over a live store. Verify the
archive digest, reject absolute paths, traversal, links and device entries,
extract into a staging directory on the destination filesystem, then verify
the manifest:

```bash
stage_tree() {
  local archive=$1 manifest=$2 destination=$3 stage parent name first_file archive_parent archive_name
  archive_parent=$(dirname -- "$archive")
  archive_name=$(basename -- "$archive")
  if ! (cd "$archive_parent" && sha256sum -c "$archive_name.sha256" >&2); then
    return 1
  fi
  parent=$(dirname -- "$destination")
  name=$(basename -- "$destination")
  if [[ ! -d "$parent" ]]; then
    printf 'destination parent does not exist: %s\n' "$parent" >&2
    return 1
  fi
  if ! stage=$(mktemp -d "$parent/.${name}.restore.XXXXXX"); then
    return 1
  fi

  if ! python - "$archive" "$name" <<'PY'
import sys
import tarfile
from pathlib import PurePosixPath

expected_root = sys.argv[2]
with tarfile.open(sys.argv[1], "r:gz") as source:
    for member in source.getmembers():
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not path.parts
            or path.parts[0] != expected_root
        ):
            raise SystemExit(f"unsafe archive path: {member.name!r}")
        if member.issym() or member.islnk() or member.isdev():
            raise SystemExit(f"unsafe archive member type: {member.name!r}")
PY
  then
    rm -rf -- "$stage"
    return 1
  fi

  if ! tar -C "$stage" --no-same-owner --no-same-permissions -xzf "$archive"; then
    rm -rf -- "$stage"
    return 1
  fi
  if [[ ! -d "$stage/$name" ]]; then
    rm -rf -- "$stage"
    return 1
  fi
  if [[ -s "$manifest" ]]; then
    if ! (cd "$stage/$name" && sha256sum -c "$manifest" >&2); then
      rm -rf -- "$stage"
      return 1
    fi
  else
    if ! first_file=$(find "$stage/$name" -type f -print -quit); then
      rm -rf -- "$stage"
      return 1
    fi
    if [[ -n "$first_file" ]]; then
      printf 'empty manifest does not match non-empty tree\n' >&2
      rm -rf -- "$stage"
      return 1
    fi
  fi
  printf '%s\n' "$stage/$name"
}

set -euo pipefail
STAGED_PAYLOADS=$(stage_tree "$BACKUP_DIR/payloads.tar.gz" "$BACKUP_DIR/payloads.manifest.sha256" "$PAYLOAD_ROOT")
if [[ "$PROFILE" != cli ]]; then
  STAGED_BLOBS=$(stage_tree "$BACKUP_DIR/blobs.tar.gz" "$BACKUP_DIR/blobs.manifest.sha256" "$BLOB_ROOT")
fi
```

For enrolled deployments wait for the corresponding role prompt before each
replacement. After all required trees pass, move the old roots into the recovery quarantine
and rename the staged roots into the exact resolved destinations. Use one
filesystem per rename so publication is atomic. Restore deployment ownership
and modes, fsync both parent directories, and do not merge a restored tree with
unverified current files.

## Recovery Validation

Keep writers stopped through step 4 and user traffic off until all checks pass:

1. Run native integrity and schema/version checks against Landscape, Sessions
   and `auth.db` where applicable.
2. Compare the selected recovery manifest's row counts and stable identifiers
   with the restored databases. A raw count without an accepted pre-restore
   reference does not prove the recovery point.
3. Check a recovered run and one of its recorded tokens. For enrolled SQLite
   use `elspeth --managed explain --settings settings.yaml --run "$RUN_ID" --token "$TOKEN_ID" --database "$LANDSCAPE_DB" --json`
   in the managed launch environment with the new pin. For managed Web,
   run as the service account with the service's environment and pipeline
   settings matching its Landscape and payload paths. Omit `--managed`
   for unenrolled installations.
4. Retrieve and re-hash payloads with retained references through
   `FilesystemPayloadStore`; the AWS deployment's maintained equivalent is the
   `verify-payloads` acceptance command. Treat a missing required payload as
   recovery loss.
5. For Web, start the service without user traffic and check that `/api/ready`
   returns HTTP 200. Through an authorised session/service path, retrieve ready
   managed blobs and prove their stored paths, sizes and content hashes agree
   with Sessions. ELSPETH does not currently ship a comprehensive offline
   all-blob verifier; record that limitation or supply a deployment-owned
   enumerating check before claiming complete blob validation.
6. Test local authentication and administrative recovery when `auth.db` was
   restored.
7. Exercise a representative authenticated workflow before reopening ingress.

`/api/ready` proves database connectivity/schema and directory writability. It
does not enumerate existing payloads or blobs, re-hash restored content, or
prove a cross-store recovery point.

For an interrupted CLI run, choose an eligible run and its original
settings. Inspect the dry-run result before executing. For enrolled SQLite
use the updated launch environment. Omit `--managed` for unenrolled stores.

```bash
elspeth --managed resume "$RUN_ID" --settings settings.yaml --database "$LANDSCAPE_DB"
elspeth --managed resume "$RUN_ID" --settings settings.yaml --database "$LANDSCAPE_DB" --execute
```

Never patch or coerce Tier-1 audit rows to make a recovery check pass. Preserve
the failed recovery set. For enrolled deployments an interrupted restore
requires the same backup. A different recovery point requires a separate
authorised restore from a verified active generation.

## Retention

Set backup and quarantine retention from deployment policy, legal requirements
and tested recovery objectives. Keep backup policy separate from
[audit retention](database-maintenance.md#audit-database-retention) and
[payload storage](database-maintenance.md#payload-retention).

## See Also

- [Database Maintenance](database-maintenance.md)
- [Incident Response](incident-response.md)
- [Resume Failed Run](resume-failed-run.md)
- [Configuration Reference](../reference/configuration.md)
