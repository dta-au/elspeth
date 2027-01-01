# Identity workflow cutover: operator handoff

Use this handoff when a new release does not support the Sessions store you
have and people were admitted in that store. Nothing is dropped: the old stores
stay unchanged with the release that wrote them, the new release gets new, empty
databases, and an administrator admits the people again there.

The order is:

1. [Finish work and export pipelines](../../CHANGELOG.md#before-stopping-0820), then stop all clients.
2. Export the people, their roles and their approvers from the stopped old store.
3. Leave the old stores as they are and set up new targets.
4. Admit the people again in the new store.
5. Send the notice and restore traffic.

This document is a procedure and a record template, not evidence that a cutover
has occurred. The rule for a store that a release does not support is in the
[store compatibility runbook](staging-session-db-recreation.md#current-procedure).
Where a platform runbook allows only fresh deployments, that rule applies; this
page does not lift it.

## Before stopping the service

Record the exact commit of the new release, its package version, and the schema
version of both stores, installed and expected. The upgrade notes name the
versions that the new release expects. Read the installed versions with
read-only queries:

- SQLite: `sqlite3 -readonly <database> 'PRAGMA user_version;'`
- PostgreSQL: `SELECT store_kind, schema_epoch FROM elspeth_schema_identity;`

If both stores have the expected version and the new release opens them, you do
not need this page.

Confirm the configured `workflow_governance`, `compartment_id`, registration
mode, token and storage quota defaults, and the list of people to admit. Decide
where the old stores and the exported files stay and who may read them. Do not
put secrets or raw identity provider claims in this record.

## Export the people from the stopped old store

Stop all clients. Back up both databases, Web data, change journals and
payloads together. The export only reads the old store. It writes three
CSV files: the people, their unrevoked roles, and their unrevoked approver
relationships. Keep the files with the same access controls as the databases.

The files hold the stored `username` and `organisation_id`, so
that you can restore them. Do not add raw claims, e-mail addresses or display
names. A role that has expired but was not revoked is exported, so that its
outcome can be recorded. Revoked roles and relationships are not exported; the
old store still has them.

For SQLite, run this on the host. `STORE_USER` is the account that owns the
database file. SQLite keeps these times in UTC without a zone; the query adds the
`Z` that the administration API expects. Reading can leave an empty `-wal` file
and a `-shm` file beside the database; leave them there.

```bash
set -euo pipefail
umask 077
: "${OLD_DB_PATH:?path of the stopped old Sessions database}"
: "${EXPORT_DIR:?protected directory for the exported files}"
: "${STORE_USER:?account that owns the old Sessions database}"
sudo test -f "$OLD_DB_PATH"
sudo install -d -m 0700 "$EXPORT_DIR"
sudo install -m 0600 /dev/null "$EXPORT_DIR/identity-mapping.pre.csv"
sudo install -m 0600 /dev/null "$EXPORT_DIR/identity-grants.pre.csv"
sudo install -m 0600 /dev/null "$EXPORT_DIR/identity-relationships.pre.csv"
sudo -u "$STORE_USER" sqlite3 -readonly -header -csv "$OLD_DB_PATH" "
  SELECT provider, subject, identity_id AS pre_cutover_identity_id,
         username, organisation_id, kind, access_state
  FROM identities ORDER BY provider, subject
" | sudo tee "$EXPORT_DIR/identity-mapping.pre.csv" >/dev/null
sudo -u "$STORE_USER" sqlite3 -readonly -header -csv "$OLD_DB_PATH" "
  SELECT i.provider, i.subject, r.identity_id AS pre_cutover_identity_id,
         r.role, r.scope, replace(r.expires_at, ' ', 'T') || 'Z' AS expires_at
  FROM identity_roles AS r JOIN identities AS i ON i.identity_id = r.identity_id
  WHERE r.revoked_at IS NULL
  ORDER BY i.provider, i.subject, r.role, r.scope
" | sudo tee "$EXPORT_DIR/identity-grants.pre.csv" >/dev/null
sudo -u "$STORE_USER" sqlite3 -readonly -header -csv "$OLD_DB_PATH" "
  SELECT f.provider AS from_provider, f.subject AS from_subject,
         r.from_identity_id AS from_pre_cutover_identity_id,
         t.provider AS to_provider, t.subject AS to_subject,
         r.to_identity_id AS to_pre_cutover_identity_id, r.relationship_type,
         replace(r.effective_from, ' ', 'T') || 'Z' AS effective_from,
         replace(r.effective_until, ' ', 'T') || 'Z' AS effective_until
  FROM identity_relationships AS r
  JOIN identities AS f ON f.identity_id = r.from_identity_id
  JOIN identities AS t ON t.identity_id = r.to_identity_id
  WHERE r.revoked_at IS NULL
  ORDER BY t.provider, t.subject, f.provider, f.subject
" | sudo tee "$EXPORT_DIR/identity-relationships.pre.csv" >/dev/null
sudo touch "$EXPORT_DIR/identity-export.complete"
```

For PostgreSQL, run `psql` on the host that keeps the files. `OLD_SESSION_URL`
is a `postgresql://` URL of the stopped old Sessions database; an account that
can read the three tables is enough. Keep it out of the service configuration.
These are client-side `\copy` exports, so `psql` writes the files on that host.
The conversion to UTC matters when a stored time had another offset.

```bash
set -euo pipefail
umask 077
: "${EXPORT_DIR:?protected directory for the exported files}"
: "${OLD_SESSION_URL:?postgresql:// URL of the stopped old Sessions database}"
mkdir -p "$EXPORT_DIR"
psql "$OLD_SESSION_URL" --no-psqlrc --set=ON_ERROR_STOP=1 \
  --command "\\copy (SELECT provider, subject, identity_id AS pre_cutover_identity_id, username, organisation_id, kind, access_state FROM identities ORDER BY provider, subject) TO '$EXPORT_DIR/identity-mapping.pre.csv' CSV HEADER" \
  --command "\\copy (SELECT i.provider, i.subject, r.identity_id AS pre_cutover_identity_id, r.role, r.scope, to_char(r.expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS expires_at FROM identity_roles AS r JOIN identities AS i ON i.identity_id = r.identity_id WHERE r.revoked_at IS NULL ORDER BY i.provider, i.subject, r.role, r.scope) TO '$EXPORT_DIR/identity-grants.pre.csv' CSV HEADER" \
  --command "\\copy (SELECT f.provider AS from_provider, f.subject AS from_subject, r.from_identity_id AS from_pre_cutover_identity_id, t.provider AS to_provider, t.subject AS to_subject, r.to_identity_id AS to_pre_cutover_identity_id, r.relationship_type, to_char(r.effective_from AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS effective_from, to_char(r.effective_until AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS effective_until FROM identity_relationships AS r JOIN identities AS f ON f.identity_id = r.from_identity_id JOIN identities AS t ON t.identity_id = r.to_identity_id WHERE r.revoked_at IS NULL ORDER BY t.provider, t.subject, f.provider, f.subject) TO '$EXPORT_DIR/identity-relationships.pre.csv' CSV HEADER"
touch "$EXPORT_DIR/identity-export.complete"
```

Compare the row totals with read-only queries on the old store: all rows of
`identities`, the rows of `identity_roles` with `revoked_at IS NULL`, and the
rows of `identity_relationships` with `revoked_at IS NULL`. For no rows, SQLite
writes an empty file and PostgreSQL a header only. No relationships is a valid
result. No people or no roles needs an explicit decision in the record. The
`identity-export.complete` file says only that the commands ended without an
error; it does not replace this comparison.

In the people file, find rows whose `provider` is `service` and whose `kind` is
not, or the reverse. Record them and leave them and their roles out of the
admission below.

Individual quotas are not in these files. Record the ones you want to keep from
the old store.

## Keep the old stores and set up new targets

Leave both old databases, their sidecar files and their payload folder where
they are. Do not delete, change or restamp them. They keep the conversations,
runs, approvals and audit records, and only the release that wrote them reads
them. Keep that release available for as long as you need those records.

Give the new release its own databases, Web data directory and empty payload
folder. For managed SQLite follow the [managed installation](../../deploy/linux-systemd/README.md)
instead of the ordinary VM steps. Enrol, then create local accounts and bootstrap
the first administrator as described below **before** starting Web. Use
`elspeth --managed composer users` in the service environment for both
commands and omit `--data-dir` and database URL overrides.

| Deployment | Old stores | New targets |
| --- | --- | --- |
| VM, SQLite | Stay in the old data and payload folders. | Create new folders and point the environment file at them, as described in [Upgrade validation: SQLite](ansible-ubuntu-deployment.md#upgrade-validation-sqlite). The first start creates the databases. |
| VM, external PostgreSQL | Both databases and the data and payload folders stay. | The database owner creates two new databases. Follow [Upgrade validation: external PostgreSQL](ansible-ubuntu-deployment.md#upgrade-validation-external-postgresql) to configure the new paths, initialize the schemas and start Web. |
| ECS/Fargate, PostgreSQL | Both databases and their payload directory stay. | Only a fresh deployment is supported. Initialize the new databases in [step 8 of the cold install](aws-ecs-cold-install.md#8-initialize-schemas-then-prove-runtime-credentials). |
| Azure Container Apps, PostgreSQL | Both databases and their payload share stay. | Only a fresh deployment is supported. Follow the [cold-install runbook](azure-container-apps-cold-install.md). |

Kubernetes has no cutover procedure yet. Do not infer one from this table.

Before using the administration API, verify that both new databases have the expected
version and that `/api/ready` returns HTTP 200. Keep public traffic away until
the end of the next section. The previous release must not open the new stores.

## Admit people again in the new store

A new Sessions store inherits no admissions. Old browser sessions are refused, so
everyone signs in again. Saved Composer secrets, conversations, workflow
requests, library entries and run history are not in the new stores.

Use the commands and the administration API below. Do not insert people, roles,
relationships or quotas with SQL.

Verify subjects with the new provider. For ordinary local sign-in, create missing accounts with
`elspeth composer users add USERNAME --data-dir NEW_DATA_DIR` as the service account.

1. **Create the first administrator.** Choose a person from the export who was
   active, whose `kind` is `human`, and who had an `admin` role without a scope
   or expiry. Without such a person, the deployment owner names one and records
   a new appointment. If setup already appointed that administrator, record the
   identity and go to step 2. Otherwise run as the service account with the
   new environment and the options described below.

   ```bash
   elspeth composer users bootstrap-admin PROVIDER SUBJECT \
     --username USERNAME --organisation-id ORGANISATION_ID \
     --note "Admission after the move to new stores"
   ```

   Give `username` exactly as exported, and omit `--organisation-id` when that
   cell is empty. Outside managed mode, the command uses `ELSPETH_WEB__SESSION_DB_URL` and
   `ELSPETH_WEB__LANDSCAPE_URL` if its environment has them. Otherwise name the
   **new** data folder with `--data-dir`. If the deployment has quota defaults,
   give both `--quota-tokens-per-day` and `--quota-storage-bytes`. The command
   prints the new identity ID. It grants `admin` without an expiry and is refused
   once an active human administrator exists.
2. **Admit the other people.** Sign in as that administrator. For each other
   exported person with `kind` `human` and `access_state` `active`, call
   `POST /api/auth/admin/identities` with `provider`, `subject`, `username`,
   `organisation_id` when it is not empty, `role: "none"` and a note. Record the
   new `identity.identity_id` next to the old ID. Do not admit pending, disabled or
   service identities this way.

   Use the signed-in administrator’s bearer token (`POST /api/auth/login` for
   local sign-in). In a separate private directory for each person, set `umask 077`. Have your
   secret store supply `admin.header` containing `Authorization: Bearer <token>`.
   Set `ORIGIN` to the trusted HTTPS service origin. Prepare `person.json` with
   the verified fields above, for example `{"provider":"local","subject":"alex","username":"alex","role":"none","note":"Approved admission"}`.

   ```bash
   umask 077
   curl --proto '=https' --fail-with-body --silent --show-error --header @admin.header --json @person.json \
     --output admission.json "${ORIGIN:?set the HTTPS origin}/api/auth/admin/identities"
   ```

   Check the response before the next person. You can also use **People & access**
   for roles and approvers in steps 3 and 4.

   If the call answers `identity_already_exists`, verify the provider and subject.
   Record an existing active identity. Only for a match in
   `GET /api/auth/admin/identities?access_state=pending` call
   `POST /api/auth/admin/identities/{identity_id}/activate` with `role: "none"`
   and a note. This does not set an `organisation_id`; record the difference. To
   avoid it, admit everyone before you restore traffic.
3. **Restore the roles.** For each exported role of a person you admitted, call
   `POST /api/auth/admin/roles` with the new `identity_id`, the `role`, a note,
   and `scope` and `expires_at` when they are not empty. Never extend an expiry.
   If it has passed, skip the role and record it as `lapsed`. The first
   administrator already has `admin`. Skip that grant. One account cannot hold `admin` together
   with `user`, `approver`, `reviewer` or `curator`, so an administrator who
   builds pipelines needs a second account with the deployment-wide role `user`.
   Restore approved quota overrides with `POST /api/workflow/quota/identities/{identity_id}`
   for each `dimension` (`tokens` or `storage`) and its decimal string `value`.
4. **Restore the approvers.** For each exported relationship whose two people
   you admitted, call `POST /api/auth/admin/relationships` with the new
   `from_identity_id` and `to_identity_id`, the `relationship_type`, a note, and
   `effective_from` and `effective_until` when they are not empty. The `from`
   person must hold an active `approver` role, and a person has at most one default
   approver. The relationship suggests an approver. It does not limit who may
   decide. Any active person with deployment-wide `approver`, other than the author, may
   decide an open request.
5. **Compare and record.** List people, roles and relationships with
   `GET /api/auth/admin/identities?access_state=active`,
   `GET /api/auth/admin/roles` and `GET /api/auth/admin/relationships`. Page through
   each list by increasing `offset` by `limit` (default 50) until a short page. Compare
   `username`, `organisation_id`, scope, expiry and time window with the export.
   Save three completed files beside the export:
   `identity-mapping.<window>.csv` with the new ID, or empty for a person left
   out; `identity-grants.<window>.csv` with the new role ID and `bootstrap`,
   `restored`, `lapsed` or `not_restored`; and
   `identity-relationships.<window>.csv` with the new relationship ID and
   `restored` or `not_restored`.
6. **Check the result.** Confirm that an admitted person can sign in and that a
   person with the role `user` can build and run a pipeline within the intended
   quota.

With `workflow_governance=on`, readiness needs a configured `compartment_id`
and, for local sign-in, a registration mode other than `open`. The intended
workflow needs at least one active approver who is not its author. Pipelines
built again in the new store need new approvals and new review requests; none is
copied. Verify one request, decision and run before you restore traffic. A
signed Landscape export of the new release must include `compartment_id`.

## Record and notice

Fill this ordinary operator record for the actual window. Store it with the
exported files. It is not a signed plan or a substitute for the product's signed
audit export.

| Field | Recorded value |
| --- | --- |
| Deployment, window and release | `<deployment>; <start/end UTC>; <version>` |
| New and previous release | `<exact commit or image digest>; <exact commit or image digest>` |
| Expected Sessions / Landscape versions | `<from the upgrade notes>` |
| Installed Sessions / Landscape versions | `<measured on the old stores>` |
| Old stores | `<location of both databases and the payload folder; who may read them; how long they stay>` |
| Exported files | `<location; row totals compared>` |
| New stores | `<location; measured versions; readiness result>` |
| People, roles and approvers | `<completed files; left out, lapsed, new appointments>` |
| Governance and quota check | `<readiness; approver; sample run>` |
| Signed export | `<format and version; compartment_id present; verifier result>` |
| Rollback | `<previous release with its own configuration and old stores; work in the new stores is not in them>` |
| Notice and traffic | `<channel and time; operator's decision>` |

Send the notice only after the people it is addressed to have been admitted
again. Do not say that everyone was admitted when the completed files show
otherwise.

```text
Subject: ELSPETH <deployment> moved to new databases — <date and window>

ELSPETH was unavailable while it moved to new databases for <release>. An
administrator has admitted the active accounts again. All previous sessions have
ended; please sign in again. If sign-in is refused although your password is
correct, contact <admin contact>.

Saved Composer secrets must be entered again before a pipeline can use them.
Conversations, run history, workflow approvals, review requests and
attestations, and the shared library start empty. The earlier records and
uploaded files are kept with the old databases. Contact <admin contact> if you
need something from them.
```
