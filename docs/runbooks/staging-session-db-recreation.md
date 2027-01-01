# Session Store Compatibility

For this candidate, startup admission preserves existing stores: do not
delete, recreate, restamp, or silently repair them. Unsupported stores are
refused before incompatible writes. This guidance provides no in-place
migration and sets no expiry for the preservation policy.

Use the [upgrade notes](../../CHANGELOG.md#0822---2027-01-01) for the release change.

## Current Cutover: 0.8.22 candidate (session epoch 89, Landscape epoch 59)

Sessions epoch 89 preserves declaration order in Composer results and prompt
inputs and distinguishes automatic source decisions from user answers.
It retains the published pipeline version and uses credential detector version 4.
The prompt shield review card for an unshielded model step is tied to its
inputs. If the input path changes, review the decision again.
Earlier Sessions stores are refused at startup.

Finish pending exports and imports with the earlier application. Preserve
it with its databases and files. Provision a new epoch-89 Sessions store,
epoch-59 Landscape database and empty payload directory together.

Before importing an exported pipeline, check each inline LLM prompt, including
system and query prompts. Public YAML contains the rendered wording of approved
definitions. If a prompt exceeds 100 words or 1,000 prose characters, copy its
complete text into a UTF-8 text file. Remove just that option from the YAML.
Upload the file to the destination session and bind it during import. For
example, for the step `classify` and option `prompt_template`, include
`"inline_blob_bindings": {"node:classify.options.prompt_template": {"blob_id": "<uploaded file ID>"}}`
in the import request alongside `yaml`. Replace the example ID with the upload's
ID. Use `system_prompt` for a system prompt. For a query use
`queries.<query name>.template` in a mapping or its zero-based position
in a list, such as `queries.0.template` for the first query.
Review the file on the new draft before running it.

An existing inline prompt can stay in place when you edit other settings
or fork your own session. You can share a review for reading. If the
rendered prompt exceeds the import limit, bind the text file before
publishing to the library or sharing a copy intended for import.

There is no migration. Reissue review links in version 3.
Drain and isolate old and new deployments.
They must not share either store, and compatibility keys do not automatically
evict existing replicas.
A run interrupted before upgrading cannot be resumed after it.
Existing compatible stores
may reopen after exact schema admission. Unsupported stores remain unchanged;
a matching epoch number alone does not establish compatible table, column,
constraint, or index shape. Startup and schema doctor must refuse incompatible
stores before writer configuration or schema repair.

Keep existing/user stores and their SQLite sidecars in place. Configure an
explicitly new database target when a fresh store is needed, keeping the
existing session, Landscape, authentication, blob, and payload data intact.
Creation is allowed only for an object-free, unstamped target. PostgreSQL
requires an empty, supported target namespace. This is not an upgrade of the
preserved store, and it does not make predecessor rows readable by this code.

Stop every worker and reader before a restore. Restore the database, matching
payload store and grant state from one verified backup set. Keep all replicas
offline until the entire set has been restored and verified. A matching store
identity alone cannot establish that the components come from the same backup.

SQLite read-only admission preserves committed database content while using
normal WAL coordination. A reader can create an empty WAL and create or update
the shared-memory (`-shm`) coordination file; leave those artifacts in place.
This does not authorize schema repair, restamping, migration, or cleanup.
Read-only probes must observe committed WAL content: do not use `immutable=1`
for a live store, because a main-file-only observation can miss that content.

Local sign-in checks the schema of `auth.db` independently and refuses
an unsupported store without changing it. ELSPETH 0.8.22 accepts an `auth.db`
written by 0.8.19 or 0.8.21. Before the first start, place a copy from the
backup in the new data directory with owner-only access. Keep the original
with its application. If the copy is refused, create the accounts again.

Passwords carry over, approvals do not. Until an administrator approves the
person in the new Sessions store, a correct password gets HTTP 401
`Invalid credentials`. [Admit the person](identity-workflow-cutover.md#admit-people-again-in-the-new-store).
Do not open registration or remove token policies to get around this.

### Current Procedure

1. Identify the configured session and Landscape targets without printing
   credentials. Preserve existing stores and their sidecars; do not run any
   historical reset procedure.
   Check `ELSPETH_WEB__SESSION_DB_URL` and `ELSPETH_WEB__LANDSCAPE_URL`
   separately. If unset, their respective defaults are `sessions.db` and
   `runs/audit.db` under `ELSPETH_WEB__DATA_DIR` (by default `data` in the
   service’s working directory).
2. Finish interrupted runs and export pipelines with the original installation
   before shutdown. Stop all clients and back up both databases, payloads,
   change journals and Web data together. Keep them with the old application.
   The Sessions database contains any saved user secrets. Anyone with a copy
   and the matching `secret_key` can decrypt them. Restrict access to the
   database, its sidecars and its backups. Decide how long to keep the
   backups and whether to use a new `secret_key` for the new installation.
   If the installation has admitted users, follow the
   [identity export steps](identity-workflow-cutover.md#export-the-people-from-the-stopped-old-store)
   while it is stopped.
   Use Sessions 89 and Landscape 59 on fresh targets.
   Choose a new Web data directory and a separate empty or absent payload
   directory per Landscape. For [managed SQLite](../../deploy/linux-systemd/README.md)
   enrol with database files and sidecars absent before writes, account setup or startup.
   For external PostgreSQL [initialize the schemas and run the runtime doctor](../../CHANGELOG.md#web-and-composer).
3. After separately authorized initialization of new targets or successful
   admission of existing compatible stores, verify their schema identities.
   A fresh Sessions store has no admissions. After verification,
   [admit people in the new store](identity-workflow-cutover.md#admit-people-again-in-the-new-store).
   For existing SQLite files, use read-only probes so an incorrect path cannot
   create a database:

```bash
sqlite3 -readonly "$DB_PATH" 'PRAGMA user_version;'         # expect 89 (== SESSION_SCHEMA_EPOCH)
sqlite3 -readonly "$LANDSCAPE_PATH" 'PRAGMA user_version;'  # expect 59 (== SQLITE_SCHEMA_EPOCH)
```

These epoch probes supplement exact shape admission; they do not replace it.
Record the session-epoch-89/Landscape-epoch-59 result for the candidate. On a
mismatch, preserve both stores and refuse candidate startup against them.
After authorized startup, test sign-in and permission to make chargeable
calls separately. Check that required user secrets have been
re-entered. The tutorial needs a usable
[default model profile](../reference/environment-variables.md#default-llm-profile-and-the-tutorial-launch-contract).
With a fresh test account, complete the tutorial’s freeform Build step,
run the pipeline, inspect its recorded audit story and finish the tutorial.
Check that the pipeline opens in Composer. Do not reset an existing user's
tutorial or data to perform this verification. If verification fails, keep
traffic stopped and preserve the stores and logs for diagnosis.
To return, stop the new installation and start the earlier application with
its own configuration, databases, payloads and Web data. Work done in the new
installation stays there. Never open the new stores with the earlier application.

### Daily token limits

Check the active policies for the person and the container.
`quota_default_tokens_per_day` requires a personal policy and
`quota_container_tokens_per_day` requires a container policy when set.
Explicit policies apply even without startup defaults. A missing required policy refuses
chargeable work with `quota_policy_missing`. For each UTC day, ELSPETH sums
reported prompt and completion tokens. Open calls add nothing until settlement.
Missing counts stay unknown in the ledger and add nothing to the total.
Once either total reaches its limit, ELSPETH refuses new chargeable work
with `quota_exceeded`.

### What the derived keys change across this boundary

Keep the original keys with the installation they belong to. Sign in again,
re-enter user secrets and compare plugin fingerprints only within the same
installation. See [key rotation](../security-assurance/07-secrets-and-key-management.md).

These epochs identify release records only. Historical
reset, deletion, and recreation instructions are not applicable.

## Prior Cutover: 0.8.21 candidate (session epoch 85, Landscape epoch 57)

The 0.8.21 candidate required fresh stores and an empty payload directory.
This included earlier builds of Sessions epoch 85, where `shared_imports`
had a different layout.

Sessions epoch 85 records the version of the credential check as 3 and stores
advisor checkpoint records without `email_redactions`. Epoch 84 records the
operation that every completed web Composer tool call was admitted as. Epoch 83 records the tools required
by each post-call hint and omits hints from source and sink inventories.
Epoch 82 records shared pipeline
imports, their files and publication attempts. It retains the Composer tool
effect receipts from epoch 80 and the private replay indexes from epoch 81.

## Prior Cutover: 0.8.15 candidate (session epoch 79, Landscape epoch 51)

[Release notes](../../CHANGELOG.md#0815---2026-11-17)

## Prior Cutover: 0.8.9 candidate (session epoch 78, Landscape epoch 50)

[Release notes](../../CHANGELOG.md#089---2026-10-21)

## Prior Cutover: 0.8.6 candidate (session epoch 76, Landscape epoch 49)

[Composer correctness and recovery](../../CHANGELOG.md#086---candidate-composer-correctness-and-recovery)

## Prior Cutover: 0.8.3 candidate (session epoch 72, Landscape epoch 49)

[Archive recovery and HTTPS](../../CHANGELOG.md#083---unreleased-archive-recovery-and-composer-https-progress-candidate)

## Prior Cutover: 0.8.1 replica recovery (session epoch 71, Landscape epoch 49)

The [replica recovery decision](../../CHANGELOG.md#081---2026-09-10-replica-recovery-and-deployment-hardening) belongs to this release.
