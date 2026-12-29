# Session Store Compatibility and Historical Reset Runbook

For this candidate, startup admission preserves existing stores: do not
delete, recreate, restamp, or silently repair them. Unsupported stores are
refused before incompatible writes. This guidance provides no in-place
migration and sets no expiry for the preservation policy.

The current guidance below supersedes every legacy reset procedure later in
this document. Those procedures are historical reference only and do not
apply to the current candidate. They do not authorize a deployment or a reset.

## Current Cutover: 0.8.22 candidate (session epoch 87, Landscape epoch 58)

Sessions epoch 87 preserves declaration order in Composer results and prompt
inputs and distinguishes automatic source decisions from user answers.
It retains the published pipeline version and uses credential detector version 4.
Earlier Sessions stores are refused at startup.

Sessions epoch 85 records the version of the credential check as 3 and stores
advisor checkpoint records without `email_redactions`. Epoch 84 records the
operation that every completed web Composer tool call was admitted as. Epoch 83 records the tools required
by each post-call hint and omits hints from source and sink inventories.
Epoch 82 records shared pipeline
imports, their files and publication attempts. It retains the Composer tool
effect receipts from epoch 80 and the private replay indexes from epoch 81.
Finish pending exports and imports with the earlier application. Preserve
it with its databases and files. Provision a new epoch-87 Sessions store,
epoch-58 Landscape database and empty payload directory together.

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
The ambiguous session epoch 73 is retired. Existing compatible stores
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

The local authentication store has its own exact schema admission. Preserving
`auth.db` does not make an older credential schema compatible: a legacy `users`
table without `credential_generation` remains untouched and is refused. A
compatible session store or identity activation cannot repair that mismatch.
Keep the compatible prior application available, or obtain separate operator
authorization for a new authentication target and account re-enrollment. This
candidate does not migrate credentials or reset the preserved authentication
store automatically.

### Current Procedure

1. Identify the configured session and Landscape targets without printing
   credentials. Preserve existing stores and their sidecars; do not run any
   historical reset procedure below.
2. Finish interrupted runs and export pipelines with the original installation
   before shutdown. Stop all clients and back up both databases, payloads,
   change journals and Web data together. Keep them with the old application.
   Use Sessions 87 and Landscape 58 on fresh targets.
   Choose a new Web data directory and a separate empty or absent payload
   directory per Landscape. For [managed SQLite](../../deploy/linux-systemd/README.md)
   enrol with database files and sidecars absent before writes, account setup or startup.
   For external PostgreSQL [initialize the schemas and run the runtime doctor](../../CHANGELOG.md#web-and-composer).
3. After separately authorized initialization of new targets or successful
   admission of existing compatible stores, verify their schema identities.
   For existing SQLite files, use read-only probes so an incorrect path cannot
   create a database:

```bash
sqlite3 -readonly "$DB_PATH" 'PRAGMA user_version;'         # expect 87 (== SESSION_SCHEMA_EPOCH)
sqlite3 -readonly "$LANDSCAPE_PATH" 'PRAGMA user_version;'  # expect 58 (== SQLITE_SCHEMA_EPOCH)
```

These epoch probes supplement exact shape admission; they do not replace it.
Record the session-epoch-87/Landscape-epoch-58 result for the candidate. On a
mismatch, preserve both stores and refuse candidate startup against them.
After separately authorized startup, a fresh test session can complete the
freeform Build step, run the pipeline, and inspect its recorded audit story.
Do not reset an existing user's tutorial or data to perform this verification.

The procedures of earlier releases below are kept as a record and must not be
run for this upgrade — their reset, deletion, and recreation instructions are not applicable.

## Prior Cutover: 0.8.21 candidate (session epoch 85, Landscape epoch 57)

The 0.8.21 candidate required fresh stores and an empty payload directory.

## Prior Cutover: 0.8.15 candidate (session epoch 79, Landscape epoch 51)

Session epoch 79 added `prompt_review_snapshots` and `prompt_file_approvals`
to bind file-backed LLM prompt review to the approved bytes. Landscape epoch 51
added `run_prompt_inputs` to record the hash of each approved prompt file a
Web run read.

## Prior Cutover: 0.8.9 candidate (session epoch 78, Landscape epoch 50)

The 0.8.9 candidate used session epoch 78, retaining authoritative committed
graph-review facts and strengthening quota custody, aggregate container storage
and shared rate-limit policy binding, with Landscape epoch 50 recording durable
provider-attempt identity on run calls. Epoch-75 readers ignore effective
completion blockers; neither distinct epoch-76 predecessor nor epoch 77 has the
combined contract. This history does not authorize restamping, resetting or
converting any predecessor.

## Prior Cutover: 0.8.6 candidate (session epoch 76, Landscape epoch 49)

The .6 candidate made committed terminal graph-review facts authoritative over
immutable snapshots. Epoch-75 readers ignore those facts and cannot preserve
effective completion blockers. This history does not authorize restamping,
resetting or converting either predecessor.

## Prior Cutover: 0.8.3 candidate (session epoch 72, Landscape epoch 49)

The 0.8.3 candidate advances the session store from epoch 71 to 72 for
durable Composer operation jobs and operation-ID ingress bindings. Landscape
remains at epoch 49. A 0.8.1 or 0.8.2 session store is incompatible: stop
the service, archive or export needed session evidence, and recreate the
session store and its matched SQLite sidecars, or have the PostgreSQL
schema owner recreate its session schema. There is no in-place migration.
Preserve a Landscape store already at epoch 49; a session-only cutover does
not justify resetting current Landscape evidence. Preserve the separate
authentication store. The service and schema doctor refuse mismatched
epochs rather than relabeling predecessor rows.

A 0.8.0 installation has session epoch 53 and Landscape epoch 38. Archive
or export needed evidence, then recreate both stale databases in the same
service-stop window, following the two-DB procedure below. The staging
reset section applies only to its named staging deployment; other
installations must use their own database-owner and deployment procedures.

The release acceptance record must cite the
session-epoch-72/Landscape-epoch-49 record. If a cutover fails, keep the
service drained and repair the epoch-72 release forward; do not roll
predecessor code over the recreated session store.

## Prior Cutover: 0.8.1 replica recovery, identity admission, prompt provenance and call mode audit (session epoch 71 and Landscape epoch 49)

0.8.1 advances `SESSION_SCHEMA_EPOCH` from 53 to 71 and Landscape
`SQLITE_SCHEMA_EPOCH` from 38 to 49. Session epoch 54 adds durable Composer
progress snapshots and exact request lifecycle leases. Landscape epoch 39
adds immutable web run-start permit binding and recoverable pre-effect
admission state. Session epoch 55 adds identity ownership foreign keys,
approval revocation provenance and durable admission/refusal decisions. Session
epoch 56 preserves sparse proposal arguments and structured validation errors.
Landscape epoch 40 adds nullable call token measures and the persisted
quota-policy/secret-wiring admission evidence. Session epoch 57 and Landscape
epoch 41 replace the runtime `resolved_prompt_template_hash` link with
`approved_prompt_artifact_hash` on interpretation events and LLM calls. The new
link hashes a versioned effective prompt artifact, including the system prompt
and query names/templates, rather than a possibly unused node fallback.
The review requirement's separate `resolved_prompt_template_hash` remains its
drift anchor; per-query execution metadata still identifies each actual template.
Old event/call hashes must not be relabelled as approved artifact hashes.
Session epoch 58 widens the three quota policy limits to 64-bit integers and
makes token-ledger prompt/completion measures nullable (unknown usage is NULL,
never zero). Landscape epoch 42 requires admission evidence v2 with per-principal
token quota usage and limits; the decoder rejects stored v1 evidence even though
the table layout is unchanged. Do not relabel old evidence as v2.
Session epoch 59 adds timestamp-leading indexes for container-wide quota scans.
Session epoch 60 adds durable fork failure diagnostics.
Session epoch 61 defaults new Composer preferences to freeform and removes the
retired default-change banner field. Recreate predecessor session databases;
do not migrate stored preferences.
Session epoch 62 requires the backend-computed nullable suggestion in durable
advisor completion-gate facts. This semantic JSON format change rejects older
stores at startup; it does not change the Landscape schema.
Session epoch 63 makes the `blob_inline_resolutions.content_hash` CHECK and the
four `blob_replacement_cleanups` evidence-hash CHECKs enforce the full lowercase
SHA-256 shape rather than the length alone, and gives every remaining session
digest column its own shape CHECK. Landscape epoch 43 does the same for every
Landscape digest column: SQLite ignores the declared `VARCHAR` width, so
`String(64)` alone admitted any text. Landscape epoch 43 also removes the
never-written `nodes.schema_hash` column and its always-null key in the exported
node record.
Landscape epoch 44 records the actual run mode and source run, links replayed
calls to their source calls, stores verify comparison decisions, and numbers
source/preflight operation occurrences under the run leader. Populated
epoch-43 Landscape stores require archive/export as needed and recreation before
this version starts; no in-place migration is supported.
Landscape epoch 45 records collector-group failure verdicts, including groups
with no arrived members. Populated epoch-44 stores also require recreation.
Landscape epoch 46 records the exact contract for each valid source row so
replay and verify can reconstruct sparse source streams. Populated epoch-45
stores require recreation.
Landscape epoch 47 indexes verification decisions in run, time, and call order
and indexes node states by run so corrupted verdict ownership can be checked
without scanning the verification table. Populated epoch-46 stores require
recreation.
Landscape epoch 48 hands each source-quarantined row to its sink through a
durable PENDING_SINK work item written with the row, and resume re-drives only
scheduler work (it never re-derives a source row). Populated epoch-47 stores
require recreation.
Landscape epoch 49 adds the audited, bounded pending-identity purge event to
the closed authentication event vocabulary. Populated epoch-48 stores require
recreation.
Session epoch 63 also adds `interpretation_events.surface_origin`: review cards raised by
the state-revert, YAML-import and E2E-seed routes now record that origin with
empty LLM provenance, where they previously wrote the route name into the
model, provider and `composer_skill_hash` columns.
Session epoch 64 adds the distinct `cost_unavailable` failure
classification so missing model pricing directs administrators to repair pricing
instead of asking users to retry an invalid provider response.
Session epoch 65 makes `completion_gates.advisor_signoff.note` a required key
in the persisted composer-meta envelope: the advisory reviewer's own bounded
words are now shown to the user beside the block, and the Tier-1 parser
refuses an envelope written without the key rather than defaulting one.
Session epoch 66 requires control-message v2 checksums that bind the origin,
provider role, schema and content together. Stored v1 control messages use
content-only checksums and cannot be replayed by this release. Recreate
epoch-65 session databases too; do not relabel them as epoch 66. Startup requires
the exact current session epoch, even when the SQL table layout is unchanged.
Session epoch 67 binds ordered coalesce branches and ordered sources in the
composer authority hashes (draft, content, private-argument and dispatch
bindings) and the advisor sign-off fingerprint. Every stored composition
content hash moves, so epoch-66 session databases cannot be re-verified and are
recreated too, whatever pipelines they hold.
Session epoch 68 adds `compose_checkpoint` and `ordinary_proposal_checkpoint`
to the closed reason vocabulary of persisted `proposal.rebased` events. They
keep pending proposals bound to the composition head across checkpoints.
Earlier readers reject these reasons, so recreate epoch-67 session stores too;
session epoch 68 does not change the Landscape schema.
Session epoch 69 adds immutable `message_ingress_receipts`: each accepted
freeform client request UUID binds to one user message and the original nullable
requested state. Recreate epoch-68 session stores before starting this schema;
do not relabel them as epoch 69.
Session epoch 70 updates the persisted tutorial Build stage and its closed
CHECK. Session epoch 71 removes the retired Composer mode selector and mode-specific
storage, and adds mode-neutral fork/revert receipts with append-only attempt
and settlement evidence. Recreate predecessor session stores before starting
this version; these session epochs do not change the Landscape schema.

These intermediate definitions
share one prepared 0.8.1 cutover; installing the intermediate ACA pair is not
required. This procedure describes an operator action, not an already
performed reset. Stop the service, archive/export required evidence, recreate
both stale stores, and install 0.8.1 using the procedure below.

The preceding 0.8.0 release advanced `SESSION_SCHEMA_EPOCH` from 35 to 53
and Landscape `SQLITE_SCHEMA_EPOCH` from 29 to 38. Its credential re-admission
guidance remains relevant when recreating these stores. Epoch 36 ensures a
committed blob deletion whose tombstone unlink or directory fsync fails remains
retryable after restart. Epoch 43 adds the `run_diagnostics` chat writer
principal so run-diagnostics LLM audit rows are attributed to their real
writer instead of the compose loop. Epoch 45 moves web Textract authoring to
operator document profiles (ADR-036): sessions authored against the old public
schema (`bucket_field` / the `deployment` alias) can no longer validate or
replay. Epoch 47 adds `auto_commit.revoked` to the closed
`proposal_events.event_type` CHECK so an auto-commit blocked by the
settlement-boundary trust-mode recheck (elspeth-01d4c6e683) leaves a durable
proposal event instead of silently falling back to the review path.
Epoch 48 adds `superseded` to the closed `interpretation_events.choice`
CHECK so a composition-state commit that extinguishes a reviewed
interpretation site terminally retires the persisted pending review in the
same transaction (elspeth-d73139155a / elspeth-dbc39dd367) instead of
leaving a zombie card that gates Run.
Epoch 49 adds the `composition_rejection_events` table: a composer
mutation-tool rejection's reason — the exact payload the planner saw —
persists durably as session data (elspeth-3e28029d2f).
Epoch 50 carries the pluggable-SSO identity substrate (elspeth-07cd19ba73):
the auth provider discriminator widens from three values to five on both
`sessions` and `user_secrets`, and the identity, org-tree and
workflow-governance tables land in the same epoch so the whole sprint costs
exactly one cutover window rather than two. Landscape advances to epoch 37 in
the same window for the matching widened CHECKs on `auth_events` and
`run_attributions`.
Epoch 53 adds the `session_read_admissions` table (elspeth-f98e0ae8b2): one
row per live shareable blob-read admission, so a released or expired read
context is refused on its next proof instead of keeping read authority until
the session is archived or deleted. Landscape advances to epoch 38:
`scheduler_events` gains an auto-incrementing `seq` primary key that is the
authoritative replay order, and `event_id` becomes a non-unique content digest
of the transition, because database-stamped events tie on `recorded_at`
inside one SQLite second or one PostgreSQL transaction.
An epoch-35 through epoch-53 database cannot represent
the complete current contract and must be recreated. Only `sessions.db` is
recreated — `data/auth.db` and the content-addressed payload store are never
deleted by this procedure; recreating the session DB severs stale payload
references.

0.7.1 advances the session store from epoch 26 through epoch 35. Epoch 27 lets
`user_preferences.freeform_intro_dismissed_at` persist the account-wide
freeform-primer preference, then to 28 so SQLite and PostgreSQL session stores
carry the same application/store/epoch identity proof. Later hard cuts add
retryable blob-deletion cleanup (36) and the `run_diagnostics` chat writer
principal (43). The universal web plugin-policy work in 0.7.1 also advances
`SQLITE_SCHEMA_EPOCH` from 22 to 23 and adds `run_web_plugin_policy`. This
table is optional per run but required in the schema: web runs receive one
policy-evidence row atomically with the run, attribution, and leader records;
CLI runs receive none. Database hardening then advances Landscape from epoch 23
to 24 and adds `tokens(row_id, run_id) -> rows(row_id, run_id)`, then advances
to 25 with a partial unique index over non-null
`artifacts(run_id, idempotency_key)` pairs. Durable sink effects advance the
Landscape to epoch 26, durable coalesce effects advance it to epoch 27, and
per-member failsink-to-primary provenance advances it to epoch 28. Epoch 29
adds canonical node output-contract hashes, run-scoped token ancestry and
validation-error links, durable batch-expansion claims, and the
transaction-owned sidecar-journal outbox. Epoch 30 adds
`token_work_items.row_union_name` so a recovered scheduler can attribute a
blocked work item to its declared row_union barrier.
Epoch 31 constrains `token_work_items.status` to the six public scheduler
states, preventing removed states such as `waiting` from being persisted.
Epoch 32 adds normalized aggregation result receipts so any committed successful
batch can resume after process death without plugin replay: transform outputs
resume expansion, passthrough outputs retain their input token identities, and
empty outputs finish their member outcomes at the atomic scheduler barrier.
Epoch 33 gives token outcomes a composite (run_id, token_id) access path. Epoch
34 adds the unified-lineage groundwork tables (`token_lineage_frames`,
`group_records`, `group_losses`) and `token_work_items.lineage_path_json`.
Epoch 35 flips lineage onto that groundwork: the tri-column
`fork_group_id`/`expand_group_id`/`branch_name` discriminators are retired
from `tokens`, `token_outcomes`, and `token_work_items` (plus
`token_outcomes.expected_branches_json`), and `token_lineage_frames`/
`lineage_path_json` become the sole lineage truth. `join_group_id` stays.
Epoch 36 binds every coalesce effect to its non-null lineage group.

Archive and recreate the session database, its sidecars, and every stale
Landscape database under the service-stop procedure below. Every predecessor
session epoch is a recreate boundary, including epoch 62. Landscape epoch 49
is the current release boundary, so a Landscape database left at epoch 48 or
below is stale and must be recreated in the same service-stop window. Any stale PostgreSQL session shape is recreated by
the schema owner; the runtime role remains DML-only.

Validate-only startup and doctor must leave stale databases unchanged. Do not
use `create_all`, `--init-schema`, an old migrator, or code rollback as an improvised repair
mechanism. `auth.db` is a separate file and is not reset. Credentials therefore
survive this cutover — but from 0.8.0, access does not follow them. Admission
moved into the recreated session DB, so every local account is refused at login
until an operator activates it. Clearing that is
[Every local account lands `pending` after this reset](#every-local-account-lands-pending-after-this-reset)
below, and it belongs to this window rather than the morning after.

The release/schema compatibility record for every candidate using this shape
must state: candidate git SHA and immutable image/task-definition identity;
session and Landscape epochs; presence of `run_web_plugin_policy`; structural
and semantics-only changes; archive/export decision and approver; destructive
reset requirement and database-operator approval; previous release identity
and epochs; forward and backward compatibility decisions; and an explicit
`rollback_permitted` decision with evidence. Older code is not compatible with
the freshly recreated current databases. Rollback across this boundary is
unsupported: keep the service drained, repair the epoch-72 release forward,
recreate fresh state, and retry. The release acceptance record must cite the
session-epoch-72/Landscape-epoch-49 record when binding candidate and rollback
decisions.

For a later candidate that has used identity administration, the window also
needs the [identity workflow cutover handoff](identity-workflow-cutover.md):
export the identity, grant and approver-edge cohort from the stopped store,
which stays unchanged; re-admit eligible people in the new store; and issue the
notice only after that re-admission succeeds. Measure the candidate's final epochs at its
exact commit rather than carrying forward the 0.8.1 values above.

Deployments crossing the 0.7.0 boundary from an older release must also account
for the historical epoch-21 to epoch-22 Landscape reset described below.

### Every local account lands `pending` after this reset

Recreating `sessions.db` recreates the new `identities` table with it, and
`data/auth.db` is deliberately not touched — so on the far side of this cutover
every pre-existing local account has a credential and no identity. Admission is
a property of issuance in 0.8.0: `LocalAuthProvider` verifies the password,
then resolves the identity row whose `identity_id` becomes the session token's
`sub`, and `_build_local_auth_provider` creates that row `active` only when
`registration_mode` is `open`. On a deployment running `closed` or
`email_verified`, every returning user therefore authenticates with the correct
password and is refused at issuance with HTTP 401 `Invalid credentials`, the
same answer as for every refused password sign-in. The recorded sign-in failure
has the category `access_pending`. The account named by `dev_admin_user` is
refused identically, and the dev-admin surface could not clear it even if it
were reachable: it manages `auth.db` credentials, not identities.

**Use the audited identity administration paths in 0.8.1.** `elspeth composer
users add` and `remove` manage the surviving credential store; they do not
activate identities. With the recreated stores initialized and the service
still withheld from ordinary traffic, create or recover the first human
administrator:

```bash
elspeth composer users bootstrap-admin local THE_ADMIN_USERNAME \
  --note "Re-admission after the 0.8.1 paired database recreation"
```

The command uses the configured Sessions and Landscape URLs or the
data-directory defaults. Supply `--session-db-url` and `--landscape-url` if
those environment settings are absent. It refuses when an active human
administrator already exists and grants no workload role. Where this
deployment issues quota policies, supply both `--quota-tokens-per-day` and
`--quota-storage-bytes` with the operator-approved values. This command is
administrator bootstrap/recovery, not a general policy backfill command.

**Pre-provision the cohort before the users come back.** Log in as that
administrator and use the authenticated identity administration API to admit
the approved cohort. `POST /api/auth/admin/identities` pre-provisions an
account before first login. For a local account use its username as `subject`,
with `provider: "local"`, the intended `role`, and a nonempty operator `note`.
The roles are `user`, `approver`, `reviewer`, or `none`.

For accounts that already have pending rows, obtain their identity IDs from
`GET /api/auth/admin/identities?access_state=pending` and use
`POST /api/auth/admin/identities/{identity_id}/activate` with `role` and `note`.
Page the listing when needed. These paths preserve activation audit and
create missing identity policy rows when both issuance defaults are
configured. Do not widen registration to admit the cohort or bypass these
paths with the historical SQL workaround.

**Daily token limits.** A configured
`quota_default_tokens_per_day` requires an active identity policy. A configured
`quota_container_tokens_per_day` requires an active container policy. A
missing required slot refuses chargeable work with `quota_policy_missing`.
Admission sums reported prompt and completion counts for the UTC day.
Open calls and missing figures add nothing. Once the personal or container
total reaches its limit, new calls are refused with `quota_exceeded`.
Explicit policy rows apply even without boot defaults.
Only an active identity with no configured token-policy requirements and no
applicable active policies receives the explicit no-quota allowance. Keep
the deployment's intended policy posture; do not remove policies as a
recovery shortcut.

Verify that an admitted account can log in again, and separately verify the
expected chargeable-admission result before reopening ordinary traffic.
Successful login does not prove that model calls are admitted.

### What the derived keys change across this boundary

0.8.0 stops handing the operator's `secret_key` to three unrelated jobs raw.
`src/elspeth/web/key_derivation.py` HKDF-derives one independent key per job,
so a disclosure of one is no longer a disclosure of all three. Two of the three
change a value that is compared against something already at rest, which is why
this delivery is bound to a window that recreates the stores:

- **`derive_session_token_key`** signs and verifies session tokens. Every token
  minted before the cutover fails verification after it, and its `sub` carries
  a username where the new code expects an `identity_id`, so every browser
  session logs in again. That re-login is what surfaces the `pending` wall
  above.
- **`derive_user_secret_master_key`** is the master key `UserSecretStore`
  stretches per secret. Rows written under the raw key cannot be decrypted
  under the derived one. This confirms an outcome the reset already guarantees
  rather than adding a hazard — `user_secrets` lives in the session DB being
  recreated, and users re-enter their secrets either way.
- **`derive_binding_generation_key`** tags plugin-binding evidence. The
  fingerprint persisted in the Landscape `run_web_plugin_policy` table and
  embedded in exported bundles takes a **different value for unchanged policy
  state**, for two independent reasons: the HMAC key changed, and so did the
  hashed payload, because `principal_scope` is `{provider}:{user_id}` and
  `user_id` is now the opaque `identity_id` rather than the username. A
  fingerprint compared across this boundary is therefore meaningless: a
  difference is not evidence that a binding rotated, and a match would not be
  evidence that nothing changed. Compare fingerprints only within one side of
  the window, and treat a pre-cutover bundle as uninterpretable against a
  post-cutover one.

`shareable_link_signing_key` is deliberately not derived — it keeps its own
independent Secrets Manager binding — and is unaffected by this boundary.

### Identity workflow cohort for a later schema cutover

When the predecessor Sessions store has an `identities` table, follow the
[identity workflow cutover handoff](identity-workflow-cutover.md) for the
stopped-store mapping, grants and approver-edge export, the restored-ID
record, role/edge re-admission, governance readiness, and operator notice.
Every old bearer session is refused after recreation because its subject is
an old `identity_id` absent from the new store. A successful login after
re-admission does not recover Composer secrets, sessions, approvals, reviews,
library entries or old session links to payload files. Pre-window signed
Landscape exports remain evidence; verify the candidate's signed export
includes `compartment_id` before declaring compatibility.

## Historical Cutover: 0.7.0 (two-DB reset)

0.7.0 advances **both** schema epochs: `SESSION_SCHEMA_EPOCH` is now 26 and
the Landscape audit DB `SQLITE_SCHEMA_EPOCH` is now 22. This is a
**two-DB reset**: follow the [Staging Reset](#staging-reset-for-elspethexamplegovau)
procedure and the [Phase 5b: Two-DB Reset](#phase-5b-two-db-reset) procedure
inside the same service-stop window. Do not run 0.7.0 against a stale
Landscape audit DB from epoch 21.

The session epoch 25→26 adds first-run tutorial resume columns to `user_preferences`
  (`tutorial_stage`, `tutorial_session_id`, `tutorial_run_id`,
  `tutorial_source_data_hash`).

The Landscape epoch change is **21→22**: `routing_events` now carries `run_id`
and composite state/edge foreign keys so routing decisions cannot cross
audit-run boundaries.

Each session epoch bump converts what would otherwise be a lazy per-row failure
into a loud boot fail-close over the **whole** session DB. 0.7.0 boot fails
closed on a stale session DB via the `_assert_schema_sentinels` guard with an
error like `SessionSchemaError: Session DB schema version 25 does not match
SESSION_SCHEMA_EPOCH=26. Pre-release ELSPETH does not migrate session
databases. Delete the session DB file and restart.` `auth.db` is a separate
file and is NOT reset — local user accounts survive this cutover.

## Historical Cutover: 0.6.0 (two-DB reset)

0.6.0 advances **both** epochs: `SESSION_SCHEMA_EPOCH` to 19 and the
Landscape audit DB `SQLITE_SCHEMA_EPOCH` to 21. Per the rule above, this
is a **two-DB reset** — run the staging procedure below *and* the
[Phase 5b: Two-DB Reset](#phase-5b-two-db-reset) procedure inside the same
service-stop window. 0.6.0 boot fails closed on a stale session DB with
`SessionSchemaError: Session DB schema version 18 does not match
SESSION_SCHEMA_EPOCH=19. Pre-release ELSPETH does not migrate session
databases. Delete the session DB file and restart.` `auth.db` is a
separate file and is NOT reset — local user accounts survive.

### Earlier cutover (historical)

P3 of `elspeth-fdebcaa79a` added `blob_inline_resolutions` to the web
session DB and bumped `SESSION_SCHEMA_EPOCH` to 12. That was a
session-only schema cutover: delete/recreate the session DB with this
runbook before deploying the build, but do not reset the Landscape DB
unless the same deploy also changes `SQLITE_SCHEMA_EPOCH`.

## Deployment Scope (Schedule 1A)

Schedule 1A's per-session write discipline (`_session_write_lock`,
`_reserve_sequence_range`, `_insert_chat_message`,
`_insert_composition_state`) is proven against **SQLite single-worker
deployments only**. The proof rests on:

- SQLite `_session_write_lock` is implemented as a process-wide
  per-session `threading.RLock` (`_sqlite_lock_for_session`). It
  serialises same-session writers within one process; it does NOT
  cross process boundaries.
- The deployed staging service (`elspeth-web.service`) runs single-worker:
  no `--workers` flag, `WEB_CONCURRENCY` unset or `1`, and the startup
  multi-worker guard in `src/elspeth/web/app.py` enforces this.
- The PostgreSQL branch of `_session_write_lock` uses
  `pg_advisory_xact_lock(...)` and is correct in principle, but is NOT
  exercised by the Schedule 1A test surface and is NOT claimed here.

**What 1A does NOT prove:**

- Multi-worker SQLite deployments (the per-session RLock cannot
  serialise across processes).
- PostgreSQL schema correctness against a live Postgres instance
  (`tests/unit/web/sessions/` runs against in-memory and file-backed
  SQLite only; the model definitions are dialect-agnostic but the
  migration path, CHECK-constraint translations, and partial-index
  semantics are not exercised against `pg_*`).
- Cross-process advisory-lock concurrency under real load.

**Where the gaps land:** Schedule 1C is the explicit home for
PostgreSQL DDL parity, advisory-lock concurrency proofs, and the
multi-worker deployment path. Operators planning to deploy
Schedule 1A on anything other than single-worker SQLite must wait
for Schedule 1C — the schema cutover is internally consistent on
Postgres in principle, but the proof obligation has not been
discharged on this branch.

The Phase 1A merge gate is therefore SQLite-only:

```bash
.venv/bin/python -m pytest tests/unit/web/ tests/integration/web/
```

A passing run of that command demonstrates SQLite-current
deployability. It does not demonstrate PostgreSQL deployability or
multi-worker safety.

## Stop/Go Gates

Before any staging reset, verify that the current Landscape schema and Landscape write/read code do not reference web-session identifiers:

```bash
rg -n "session_id|chat_message_id|composition_state_id" src/elspeth/core/landscape
```

Expected for the current architecture: no output.

If this command finds a reference, stop. Inspect the table/column and decide whether deleting `sessions.db` would orphan Landscape audit rows. Do not reset the session database until the owning issue has explicit orphaning analysis and a preservation plan.

For SQLite deployments, also inspect the live Landscape database schema after resolving the active Landscape URL:

```bash
sqlite3 /path/to/audit.db ".schema" | grep -E "session_id|chat_message_id|composition_state_id"
```

Expected for the current architecture: no output.

If this command prints any table definition, stop and preserve both databases until the relationship is understood.

## Resolve Database Paths

Resolve the active session DB from `WebSettings.get_session_db_url()` semantics:

- If `ELSPETH_WEB__SESSION_DB_URL` is set, that is the session database URL.
- Otherwise, if `ELSPETH_WEB__DATA_DIR` is set, the default session DB is `${ELSPETH_WEB__DATA_DIR}/sessions.db`.
- Otherwise, the code default is `data/sessions.db` relative to the process working directory.

Resolve the active Landscape DB separately:

- If `ELSPETH_WEB__LANDSCAPE_URL` is set, that is the Landscape URL.
- Otherwise, the default Landscape DB is `${ELSPETH_WEB__DATA_DIR}/runs/audit.db`, or `data/runs/audit.db` if `ELSPETH_WEB__DATA_DIR` is unset.

Never print secret values from `deploy/elspeth-web.env`. It is acceptable to print only the derived file paths after redacting credentials and confirming they are SQLite paths.

## Local Or Dev Reset

**Historical procedure only; not applicable to the current candidate.**
Follow the [Current Procedure](#current-procedure) to preserve existing stores.

1. Stop the local web process or ensure no process is using the session DB.
2. Confirm the path is the session DB, not Landscape:

   ```bash
   sqlite3 /path/to/sessions.db ".tables"
   ```

   Expected session tables include `sessions`, `chat_messages`, `composition_states`, `runs`, `run_events`, `blobs`, `blob_run_links`, `user_secrets`, and `audit_access_log`. `initialize_session_schema()` validates the metadata table set exactly; a guide that lists fewer tables than the live metadata is stale and cannot be used as cutover evidence.

3. Archive the session DB artifact set before deleting it. For SQLite, `sessions.db`, `sessions.db-wal`, `sessions.db-shm`, and `sessions.db-journal` are one rollback/recreate unit — never archive or delete only the main file:

   ```bash
   for artifact in /path/to/sessions.db /path/to/sessions.db-wal /path/to/sessions.db-shm /path/to/sessions.db-journal; do
       if [ -e "$artifact" ]; then
           cp -a "$artifact" "${artifact}.before-reset"
       fi
   done
   ```

4. Delete or move the confirmed session DB artifact set (main file plus `-wal`, `-shm`, and `-journal` sidecars together). Mixing a new main file with stale sidecars, or restoring a main file without its sidecars, is not a valid reset.
5. Start the web process. `initialize_session_schema()` recreates the DB with current metadata.
6. Create a new session through the web API or UI. A startup `SessionSchemaError` means a stale session DB is still being used.

## Phase 5b: Two-DB Reset

**Historical procedure only; not applicable to the current candidate.**
A Landscape store that the running release does not support is refused and
stays unchanged. Follow the [Current Procedure](#current-procedure): keep the
store and configure a new target. There is no supported in-place path for
SQLite or PostgreSQL predecessor schemas. Read-only and `create_tables=False`
inspection opens report incompatibility without mutation. The PostgreSQL schema
owner initializes a new target; the runtime role remains DML-only.

Historical rationale remains unchanged: Phase 4 changed both epochs for
tutorial completion and run/audit-story replay. Phase 5b also required deleting
the stale Landscape database because old `calls_table` rows lacked the current
`resolved_prompt_template_hash`; keeping them would violate the cross-DB
byte-equality invariant asserted by
`tests/integration/web/composer/test_interpretation_runtime_handoff.py` on the
first composer run.

Authority: current source epoch constants and schema tests:
`src/elspeth/web/sessions/models.py:SESSION_SCHEMA_EPOCH`,
`src/elspeth/core/landscape/schema.py:SQLITE_SCHEMA_EPOCH`, and
`tests/unit/core/landscape/test_schema_epoch_and_required_columns.py`.

### Two-DB preconditions

1. The Stop/Go Gates above have been run for the session DB.
2. The approved cutover record explicitly requires destructive Landscape
   recreation. Historical examples include the Phase 4 tutorial dual-schema
   cutover, Phase 5b schema changes, and the 0.7.0 epoch-26 / epoch-22 release
   cutover.
3. The operator has resolved the active Landscape DB path per "Resolve Database Paths" above:
   - If `ELSPETH_WEB__LANDSCAPE_URL` is set, that is the Landscape URL.
   - Otherwise the default is `${ELSPETH_WEB__DATA_DIR}/runs/audit.db`, or `data/runs/audit.db` if `ELSPETH_WEB__DATA_DIR` is unset.
4. The operator has explicitly signed off on losing the Landscape audit history
   in staging. The two-DB reset destroys staging audit data alongside session
   data; this is acceptable for staging only.

### Two-DB procedure (in addition to the staging session-DB reset below)

When the destructive preconditions apply, run after
`sudo systemctl stop "$SERVICE"` and before
`sudo systemctl start "$SERVICE"` in the staging procedure. Both DBs are reset
under the same service-stop window. Archive the matched Landscape artifact set
when evidence retention requires it, then delete every predecessor artifact.
The archive is evidence only, not an input to the current release.

```bash
# Continuing from the staging procedure: $PROJECT_ROOT, $ENV_FILE, $SERVICE,
# $PROJECT_ROOT_CANON already resolved; $SERVICE is stopped.

LANDSCAPE_URL="$(grep -E '^ELSPETH_WEB__LANDSCAPE_URL=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
DATA_DIR="$(grep -E '^ELSPETH_WEB__DATA_DIR=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"

if [ -n "$LANDSCAPE_URL" ]; then
    case "$LANDSCAPE_URL" in
        sqlite:///*) LANDSCAPE_PATH="${LANDSCAPE_URL#sqlite:///}" ;;
        sqlite:////*) LANDSCAPE_PATH="/${LANDSCAPE_URL#sqlite:////}" ;;
        *) echo "REFUSING: this SQLite reset procedure cannot recreate a non-sqlite Landscape store." >&2; exit 1 ;;
    esac
elif [ -n "$DATA_DIR" ]; then
    LANDSCAPE_PATH="$DATA_DIR/runs/audit.db"
else
    LANDSCAPE_PATH="$PROJECT_ROOT/data/runs/audit.db"
fi

case "$LANDSCAPE_PATH" in
    /*) ;;
    *) LANDSCAPE_PATH="$PROJECT_ROOT/$LANDSCAPE_PATH" ;;
esac
LANDSCAPE_PATH="$(realpath -m "$LANDSCAPE_PATH")"

case "$LANDSCAPE_PATH" in
    "$PROJECT_ROOT_CANON"/*) ;;
    *) echo "REFUSING: LANDSCAPE_PATH is outside $PROJECT_ROOT_CANON: $LANDSCAPE_PATH" >&2; exit 1 ;;
esac

LANDSCAPE_ARTIFACTS=(
    "$LANDSCAPE_PATH"
    "$LANDSCAPE_PATH-wal"
    "$LANDSCAPE_PATH-shm"
    "$LANDSCAPE_PATH-journal"
)

if command -v fuser >/dev/null 2>&1; then
    for artifact in "${LANDSCAPE_ARTIFACTS[@]}"; do
        if [ -e "$artifact" ] && sudo fuser "$artifact" >/dev/null 2>&1; then
            echo "REFUSING: $artifact is still open after $SERVICE stopped." >&2
            sudo fuser -v "$artifact" >&2 || true
            exit 1
        fi
    done
fi

FOUND_LANDSCAPE_ARTIFACT=0
for artifact in "${LANDSCAPE_ARTIFACTS[@]}"; do
    if [ -e "$artifact" ]; then
        FOUND_LANDSCAPE_ARTIFACT=1
    fi
done

if [ "$FOUND_LANDSCAPE_ARTIFACT" -eq 1 ]; then
    LANDSCAPE_SNAPSHOT_DIR="$LANDSCAPE_PATH.pre-two-db-reset.$(date -u +%Y%m%dT%H%M%SZ)"
    sudo mkdir -p "$LANDSCAPE_SNAPSHOT_DIR"
    for artifact in "${LANDSCAPE_ARTIFACTS[@]}"; do
        if [ -e "$artifact" ]; then
            sudo cp -a "$artifact" "$LANDSCAPE_SNAPSHOT_DIR/$(basename "$artifact")"
        fi
    done
    echo "Archived existing Landscape DB artifact set to $LANDSCAPE_SNAPSHOT_DIR"
fi

for artifact in "${LANDSCAPE_ARTIFACTS[@]}"; do
    sudo rm -f "$artifact"
done
```

`LandscapeDB.from_url(...)` recreates the audit DB on the first pipeline execution after restart.

### Two-DB verification

After both DBs are reset, both health checks pass, and a new session is created through the UI:

1. Run the canonical composer test case end-to-end (`create a list of 5 government web pages and use an LLM to rate how cool they are`) so a composer pipeline executes at least one LLM call.
2. Confirm the service journal contains no `AssertionError` or invariant-violation traceback referencing `resolved_prompt_template_hash` or `test_interpretation_runtime_handoff`.
3. Confirm both `sessions.db` and `audit.db` were recreated by the service (file mtime is later than the service start time).

If the invariant fires, do not retry. Stop the service, preserve both DB snapshots, and inspect the diverging hashes against the deployed commit.

## Skill Changes Require Service Restart, Not Reload

The Composer LLM system prompt is loaded from `src/elspeth/web/composer/skills/pipeline_composer.md` through the module-level `@lru_cache` on `build_system_prompt`. Cache entries live for the process lifetime and are not invalidated by file mtime, `SIGHUP`, or `systemctl reload`.

When deploying skill-content changes such as Phase 5a.8 (`34d272360` — inline_blob preference for chat-typed source data) and Phase 5b.8 (`d6219faa2` — teaching the LLM when to call `request_interpretation_review`), or any future edit to `pipeline_composer.md`:

```bash
sudo systemctl restart elspeth-web.service
```

`systemctl reload` is not sufficient and will silently serve the previous skill text.

After restart, verify by composing a new session and confirming the new guidance is reflected in the assistant's behaviour (for Phase 5b.8: the LLM offers `request_interpretation_review` when the composition includes a non-trivial interpretive choice; for Phase 5a.8: simple chat-typed source data prefers `inline_blob` over CSV upload).

## Staging Reset For `elspeth.example.gov.au`

**Historical procedure only; not applicable to the current candidate.**
Follow the Current Procedure above to preserve existing/user stores. The
commands below describe an earlier, explicitly destructive staging reset.

The staging site is a source-checkout systemd/Caddy deployment from `/srv/elspeth`, not the generic VM/Docker flow. When a pre-release plan changes the session DB schema (e.g. composer-progress-persistence Phase 1A and later schema-changing phases), the schema validator at startup refuses a stale DB. The cutovers described here archived, deleted and recreated it; the Current Procedure keeps it and configures a new target. Row-level `DELETE FROM chat_messages` / `DELETE FROM composition_states` is incorrect: it leaves the old table shape behind and startup rejects the stale DB.

For an ordinary frontend rebuild and backend restart that does not require a
schema reset, use
[Caddy development install refresh](caddy-development-refresh.md). Do not run
this destructive reset procedure merely to refresh application code or assets.

This procedure destroys staging session rows, chat history, composition states, audit access log rows, runs, run events, blob/blob-link database records, and encrypted `user_secrets` stored in the web session DB. It does not delete blob payload files under the data directory, payload storage, legacy issue tracker state, or source files. **If the deploy changes only the session DB schema, do not touch a current Landscape audit DB. No predecessor schema is transformed in place.** **Do not run any of this outside staging.**

For SQLite, `sessions.db`, `sessions.db-wal`, `sessions.db-shm`, and `sessions.db-journal` are handled as one matched artifact set for archive, deletion, and recreation.

### Preconditions

1. The host is the staging host for `elspeth.example.gov.au`.
2. No human operator is mid-session.
3. The source checkout at `/srv/elspeth` is on the commit being deployed.
4. `deploy/elspeth-web.env` has been inspected directly for session DB settings without printing secret values.
5. The Stop/Go Gates above have been run: Landscape code/schema must not reference web-session identifiers.
6. The candidate source ref has been recorded. Archived predecessor databases
   are evidence only and are never opened by the current release.
7. The live SQLite deployment is single-worker: the operator-local `deploy/elspeth-web.service` has no `--workers` flag, `WEB_CONCURRENCY` is unset or `1`, and the startup multi-worker guard in `src/elspeth/web/app.py` remains enabled.
8. The operator has explicitly signed off on the `user_secrets` blast radius and
   has a documented re-entry/reseed procedure before users resume Composer work.
   **Any archive is a long-lived copy of live encrypted secret material and is
   retained as evidence, not as a recovery database.** From 0.8.0 the
   `user_secrets` rows are encrypted under a key HKDF-derived from
   `settings.secret_key` (`derive_user_secret_master_key`); rows in an archive
   taken from an earlier store were encrypted under the raw key. Derivation
   does not narrow the blast radius here — anyone holding `settings.secret_key`
   can produce either key — so if the key is reused, the archive remains
   decryptable exactly as before. Decide the key-rotation and archive-retention
   outcomes up front and record them in the deploy plan.
9. No other host-side process is writing the SQLite DB. The procedure stops `elspeth-web.service` and checks open handles before copying; if another process still has the main DB or a sidecar open, stop and identify it before continuing.

### Procedure

Use a host shell with `systemctl` and `sudo` access. The Codex sandbox cannot run this procedure end-to-end.

```bash
set -euo pipefail

PROJECT_ROOT="/srv/elspeth"
ENV_FILE="$PROJECT_ROOT/deploy/elspeth-web.env"
SERVICE="elspeth-web.service"
PROJECT_ROOT_CANON="$(realpath -m "$PROJECT_ROOT")"

if [ "$(pwd)" != "$PROJECT_ROOT" ]; then
    echo "REFUSING: run from $PROJECT_ROOT so relative defaults are unambiguous." >&2
    exit 1
fi

if ! systemctl show "$SERVICE" --property=FragmentPath --value | grep -q "elspeth-web.service"; then
    echo "REFUSING: $SERVICE is not the active staging service." >&2
    exit 1
fi

# Resolve the DB path without echoing the environment file. Secrets may
# live in the same file. Precedence:
#   1. ELSPETH_WEB__SESSION_DB_URL=file-or-sqlite-url
#   2. ELSPETH_WEB__DATA_DIR/sessions.db
#   3. /srv/elspeth/data/sessions.db
SESSION_DB_URL="$(grep -E '^ELSPETH_WEB__SESSION_DB_URL=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
DATA_DIR="$(grep -E '^ELSPETH_WEB__DATA_DIR=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"

if [ -n "$SESSION_DB_URL" ]; then
    case "$SESSION_DB_URL" in
        sqlite:///*) DB_PATH="${SESSION_DB_URL#sqlite:///}" ;;
        sqlite:////*) DB_PATH="/${SESSION_DB_URL#sqlite:////}" ;;
        *) echo "REFUSING: this SQLite reset procedure cannot recreate a non-sqlite session store." >&2; exit 1 ;;
    esac
elif [ -n "$DATA_DIR" ]; then
    DB_PATH="$DATA_DIR/sessions.db"
else
    DB_PATH="$PROJECT_ROOT/data/sessions.db"
fi

case "$DB_PATH" in
    /*) ;;
    *) DB_PATH="$PROJECT_ROOT/$DB_PATH" ;;
esac
DB_PATH="$(realpath -m "$DB_PATH")"

case "$DB_PATH" in
    "$PROJECT_ROOT_CANON"/*) ;;
    *) echo "REFUSING: DB_PATH is outside $PROJECT_ROOT_CANON: $DB_PATH" >&2; exit 1 ;;
esac

DB_ARTIFACTS=(
    "$DB_PATH"
    "$DB_PATH-wal"
    "$DB_PATH-shm"
    "$DB_PATH-journal"
)

echo "Resolved staging session DB path: $DB_PATH"
read -r -p "Archive and recreate this staging DB? Type RECREATE to continue: " CONFIRM
if [ "$CONFIRM" != "RECREATE" ]; then
    echo "Aborted."
    exit 1
fi

sudo systemctl stop "$SERVICE"

if command -v fuser >/dev/null 2>&1; then
    for artifact in "${DB_ARTIFACTS[@]}"; do
        if [ -e "$artifact" ] && sudo fuser "$artifact" >/dev/null 2>&1; then
            echo "REFUSING: $artifact is still open after $SERVICE stopped." >&2
            sudo fuser -v "$artifact" >&2 || true
            exit 1
        fi
    done
fi

# Checkpoint the WAL into the main DB FIRST so the archive captures a
# self-contained copy. The session DB also stores the encrypted
# UserSecretStore (constructed on the session engine in app.py:
# `UserSecretStore(session_engine,
# derive_user_secret_master_key(settings.secret_key))`), so the -wal
# sidecar can hold uncheckpointed encrypted secret material. Folding the
# WAL into the main file means the long-lived archive does not depend on a
# matched -wal/-shm sidecar set to be readable, and no secret rows are
# stranded in a sidecar at archive time. Guard on existence: a missing DB
# is the first-deploy case, and running sqlite3 against an absent path
# would create a junk 0-byte file that the archive loop would then copy.
if [ -e "$DB_PATH" ]; then
    sqlite3 "$DB_PATH" 'PRAGMA wal_checkpoint(TRUNCATE);'
fi

FOUND_DB_ARTIFACT=0
for artifact in "${DB_ARTIFACTS[@]}"; do
    if [ -e "$artifact" ]; then
        FOUND_DB_ARTIFACT=1
    fi
done

if [ "$FOUND_DB_ARTIFACT" -eq 1 ]; then
    SNAPSHOT_DIR="$DB_PATH.pre-phase1.$(date -u +%Y%m%dT%H%M%SZ)"
    sudo mkdir -p "$SNAPSHOT_DIR"
    for artifact in "${DB_ARTIFACTS[@]}"; do
        if [ -e "$artifact" ]; then
            sudo cp -a "$artifact" "$SNAPSHOT_DIR/$(basename "$artifact")"
        fi
    done
    echo "Archived existing DB artifact set to $SNAPSHOT_DIR"
fi

# The archive is evidence, not the restoration input. For a predecessor
# identity store, pause here while the operator exports its cohort from the
# stopped live DB, as described in identity-workflow-cutover.md. The reset
# cannot continue until all three export files exist. A pre-identity store
# has no cohort to export and is handled by the older pending-account path.
if [ -e "$DB_PATH" ]; then
    IDENTITY_TABLE=$(sqlite3 "$DB_PATH" "SELECT name FROM sqlite_master WHERE type='table' AND name='identities';")
    if [ "$IDENTITY_TABLE" = identities ]; then
        echo "Export the identity cohort now; see docs/runbooks/identity-workflow-cutover.md."
        read -r -p "After export and row-total comparison succeed, type EXPORTED to continue: " EXPORT_CONFIRM
        if [ "$EXPORT_CONFIRM" != EXPORTED ]; then
            echo "REFUSING: identity cohort export was not confirmed." >&2
            exit 1
        fi
        sudo test -f "$SNAPSHOT_DIR/identity-mapping.pre.csv"
        sudo test -f "$SNAPSHOT_DIR/identity-grants.pre.csv"
        sudo test -f "$SNAPSHOT_DIR/identity-relationships.pre.csv"
        sudo test -f "$SNAPSHOT_DIR/identity-export.complete"
    fi
fi

for artifact in "${DB_ARTIFACTS[@]}"; do
    sudo rm -f "$artifact"
done
sudo systemctl start "$SERVICE"

curl --unix-socket /run/elspeth/uvicorn.sock -fsS http://localhost/api/health
curl -fsS https://elspeth.example.gov.au/api/health
sudo systemctl status "$SERVICE" --no-pager --lines=20
```

`initialize_session_schema()` recreates the file on service startup. If either health check fails, inspect `journalctl -u elspeth-web.service --no-pager -n 80` before retrying.

After health checks pass, prove the recreated session store and compatible
Landscape store carry the current hard-cut sentinels before creating any
session. If `LANDSCAPE_PATH` is not already set,
resolve it with the Phase 5b procedure above before running these probes:

```bash
sqlite3 "$DB_PATH" 'PRAGMA user_version;'         # expect 72 (== SESSION_SCHEMA_EPOCH)
sqlite3 "$LANDSCAPE_PATH" 'PRAGMA user_version;'  # expect 49 (== SQLITE_SCHEMA_EPOCH)
```

Any predecessor schema epoch is not repairable in place. If a probe shows one,
keep the service drained, leave that store unchanged and follow the Current
Procedure. Keep a Landscape store already at epoch 49. Create a new
session through the API or UI and confirm no
`SessionSchemaError` appears in the service journal.

#### Current epoch + Composer smoke verification

Confirm the recreated session DB and the current Landscape audit DB carry
the required epoch sentinels, then drive a fresh freeform tutorial through its Run, Audit, and
Graduation capstone to prove the candidate serves the recreated schemas cleanly:

```bash
# Confirm the recreated session DB carries the new epoch sentinel.
sqlite3 "$DB_PATH" 'PRAGMA user_version;'         # compare with deployed SESSION_SCHEMA_EPOCH

# If LANDSCAPE_PATH is not already set from the two-DB reset procedure, resolve
# it with that procedure's Landscape path block before running this check.
sqlite3 "$LANDSCAPE_PATH" 'PRAGMA user_version;'  # compare with deployed SQLITE_SCHEMA_EPOCH
```

If either `PRAGMA user_version` is not the expected value, the running process
is serving a stale or non-recreated DB; stop and re-resolve the paths per
"Resolve Database Paths" before continuing.

Then run a fresh-session smoke through the UI:

1. Use a new account, or reset the tutorial from Composer preferences on a
   test account.
2. Start the first-run tutorial and complete its freeform Build step.
3. Run the resulting pipeline and inspect its recorded audit story.
4. Graduate into an ordinary Composer session.

Confirm the service journal shows **no** `SessionSchemaError`, no Composer
HTTP 500, and no `UnresolvedInterpretationPlaceholderError`. Any of these in
the journal means the deploy is not clean — stop and inspect before handing
staging back to users.

Before handing staging back to users, verify the `user_secrets` outcome the operator chose in the preconditions. Confirm the affected composer/provider flow reports the expected missing-secret state and that the operator has re-entered or reseeded any required staging secrets. Never reopen the predecessor archive in the current release. On the 0.8.0 cutover, every local account is `pending` until an operator activates it, per [Every local account lands `pending` after this reset](#every-local-account-lands-pending-after-this-reset). On a later identity-workflow cutover, finish the [cohort re-admission and notice](identity-workflow-cutover.md#admit-people-again-in-the-new-store) before handing the service back.

At the **end of the deploy window**, destroy or secure the archive directories created above. Each is a long-lived copy of live encrypted secret material. It is only inert if `settings.secret_key` was **rotated** during this deploy; if the key was reused, the archive is decryptable with the running app's key, so an unattended snapshot directory is equivalent to leaving a readable copy of every staging secret on disk. Deriving the encryption key from `settings.secret_key` rather than using it raw does not change that conclusion: the derivation is deterministic and unsalted, so holding `settings.secret_key` still yields the key the archived rows were written under. If evidence retention requires keeping an archive, rotate `settings.secret_key` or move the archive to access-controlled storage.

### Failed Cutover

If the fresh current release fails, keep the service stopped, preserve the
failed fresh stores and logs for diagnosis, fix the current release, then repeat
the uninstall/recreate/reinstall procedure. Do not restore predecessor source
or databases as the repair path.

### Why DELETE Is Forbidden For Schema-Changing Phases

Row deletion does not add columns, CHECK constraints, FKs, or indexes. For schema-changing Phase plans (Phase 1A introduces NOT NULL `chat_messages.sequence_no`, NOT NULL `chat_messages.writer_principal`, NOT NULL `composition_states.provenance`, and the new `audit_access_log` table), row deletion leaves a stale DB shape that the startup schema validator correctly rejects. The validator is primarily a name/shape guard for expected tables, columns, CHECK names, and index names; it is not a compatibility migration engine and must not be treated as proof that stale CHECK expressions, partial-index predicates, or old table layouts are safe. Those phases used archive/delete/recreate. Under the Current Procedure an unsupported store is kept and a new target is configured. In the historical reset, archive and deletion had to handle the SQLite main DB plus `-wal`, `-shm`, and `-journal` sidecars as a single artifact set; mixing a new main file with stale sidecars is not a valid reset.

## Failure Handling

- If the stop/go grep finds Landscape references to session identifiers, do not reset. Preserve both databases and create or update the rollout issue with the reference evidence.
- If startup still fails with `SessionSchemaError`, the running process is pointing at a different stale `sessions.db` than the one reset. Re-resolve `WebSettings.get_session_db_url()` from the live environment.
- If `systemctl` or `sudo` fails from the sandbox, report the exact blocker and have the operator run the host-side restart. Do not claim staging was restarted or live-verified from inside the sandbox.
